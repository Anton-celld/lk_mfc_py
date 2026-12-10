"""Request-scoped Gateway SSO. Only signed claims authorize access."""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path


class GatewayError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def decode(part):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", part):
        raise ValueError("bad base64")
    data = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    if base64.urlsafe_b64encode(data).decode().rstrip("=") != part:
        raise ValueError("noncanonical base64")
    return data


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate claim")
        result[key] = value
    return result


def obj(part):
    value = json.loads(decode(part), object_pairs_hook=pairs)
    if not isinstance(value, dict):
        raise ValueError("bad object")
    return value


class GatewayAuth:
    def __init__(self, cfg):
        self.target = cfg.get("target_service")
        self.secret = os.environ.get("SERVICE_TOKEN_SECRET", "").encode()
        if not isinstance(self.target, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", self.target) or len(self.secret) < 32:
            raise ValueError("Gateway target and SERVICE_TOKEN_SECRET (32+ bytes) required")
        self.rules = cfg.get("staff_rules", [])
        if not isinstance(self.rules, list):
            raise ValueError("staff_rules must be an array")
        for r in self.rules:
            if not isinstance(r, dict) or not isinstance(r.get("active_role"), str) or r["active_role"] in ("student", "graduate", "test_student") or not isinstance(r.get("grant"), str) or not r["grant"].startswith("mfc-staff-") or r.get("role") not in ("staff", "admin") or r.get("identifier_type") not in ("tabnum", None) or (r["role"] == "staff" and r.get("identifier_type") != "tabnum"):
                raise ValueError("invalid staff rule")
        path = os.environ.get("MFC_GATEWAY_IDENTITY_MAP")
        self.mapping = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=pairs) if path else {}
        if not isinstance(self.mapping, dict):
            raise ValueError("invalid identity map")

    def identity(self, token, *, now=None):
        try:
            if not isinstance(token, str) or len(token) > 16384:
                raise ValueError()
            head, body, signature = token.split(".")
            header = obj(head)
            if header.get("alg") != "HS256" or "crit" in header:
                raise ValueError()
            expected = hmac.new(self.secret, (head+"."+body).encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(decode(signature), expected):
                raise ValueError()
            p = obj(body)
            ts = int(time.time() if now is None else now)
            exp = p.get("exp")
            if type(exp) is not int or not ts < exp <= ts + 310 or p.get("targetService") != self.target:
                raise ValueError()
            for k in ("iat","nbf"):
                if k in p and (type(p[k]) is not int or p[k] > ts + (10 if k == "iat" else 0)):
                    raise ValueError()
            if "iat" in p and not p["iat"] < exp <= p["iat"] + 300:
                raise ValueError()
            uid, roles = p.get("userId"), p.get("userRoles")
            if type(uid) is not int or uid <= 0 or not isinstance(roles, list) or not roles or any(not isinstance(x,str) or not x for x in roles):
                raise ValueError()
        except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
            raise GatewayError(401, "Недействительный или просроченный токен шлюза") from None
        if "no-svc-"+self.target in roles or "svc-"+self.target not in roles:
            raise GatewayError(403, "Нет доступа к МФЦ")
        active, identifier, kind = p.get("activeRole"), p.get("identifier"), p.get("identifierType")
        if active is None or active == "":
            raise GatewayError(409, "Выберите конкретную роль в личном кабинете")
        if not isinstance(active,str) or active not in roles:
            raise GatewayError(403, "Активная роль не подтверждена")
        valid = isinstance(identifier,str) and 0 < len(identifier) <= 128 and bool(identifier.strip()) and not any(ord(c)<32 or ord(c)==127 for c in identifier)
        if active == "student":
            if kind != "recordbook" or not valid:
                raise GatewayError(409, "Выберите зачётную книжку")
            user_map = self.mapping.get(str(uid))
            entry = user_map.get(identifier) if isinstance(user_map,dict) else None
            if not isinstance(entry,dict):
                raise GatewayError(409, "Не настроено сопоставление зачётки с 1С")
            person, program = entry.get("person"), entry.get("program")
            if not isinstance(person,str) or not re.fullmatch(r"[\w.-]{1,128}",person) or not isinstance(program,str) or not program or len(program)>128:
                raise GatewayError(409, "Некорректное сопоставление с 1С")
            return dict(person=person, program=program, role="student", name="Студент", user_id=uid, identifier=identifier)
        matches = {(r["role"],r.get("identifier_type")) for r in self.rules if r["active_role"]==active and r["grant"] in roles}
        if len(matches)!=1:
            raise GatewayError(403, "Нет однозначно назначенных полномочий МФЦ")
        role, required = next(iter(matches))
        if required=="tabnum" and (kind!="tabnum" or not valid):
            raise GatewayError(409, "Выберите табельный номер")
        if required is None and (identifier not in (None,"") or kind not in (None,"")):
            raise GatewayError(403, "Некорректный административный контекст")
        return dict(person="portal:"+str(uid), role=role, name="Администратор" if role=="admin" else "Сотрудник", user_id=uid, identifier=identifier)
