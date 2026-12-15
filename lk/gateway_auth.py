"""Request-scoped Gateway SSO. Only signed claims authorize access."""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import unicodedata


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

def recordbook_key(value):
    if not isinstance(value, str):
        return None
    value = unicodedata.normalize("NFKC", value.replace("№", "")).upper()
    value = "".join(c for c in value if not c.isspace())
    return value if 0 < len(value) <= 32 and all(
        unicodedata.category(c)[0] in "LN" or c in "-/._" for c in value
    ) else None


def program_for_book(person, identifier):
    key = recordbook_key(identifier)
    programs = person.get("programs") if isinstance(person, dict) else None
    if not key or not isinstance(programs, list):
        raise GatewayError(409, "Не подтверждена выбранная зачётная книжка")
    matches = [p for p in programs if isinstance(p, dict) and recordbook_key(p.get("book")) == key]
    pid = matches[0].get("id") if len(matches) == 1 else None
    if type(pid) not in (str, int) or not str(pid).strip() or len(str(pid)) > 128:
        raise GatewayError(409, "Не подтверждена программа для выбранной зачётной книжки")
    # Не используем один идентификатор программы для двух разных записей.
    if sum(1 for p in programs if isinstance(p, dict) and str(p.get("id")) == str(pid)) != 1:
        raise GatewayError(409, "Неоднозначная программа для выбранной зачётной книжки")
    return str(pid)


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
            if (type(exp) is not int or not ts < exp <= ts + 310
                    or p.get("targetService") != self.target or p.get("serviceName") != "api-gateway"):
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
            if kind != "recordbook" or not valid or not recordbook_key(identifier):
                raise GatewayError(409, "Выберите зачётную книжку")
            person = p.get("mfcPersonId")
            if not isinstance(person,str) or not re.fullmatch(r"[\w.-]{1,128}",person):
                raise GatewayError(409, "Нет подтверждённой привязки к физлицу 1С")
            return dict(person=person, role="student", name="Студент", user_id=uid, identifier=identifier)
        eligible = [r for r in self.rules if r["active_role"] == active and r["grant"] in roles]
        if not eligible:
            raise GatewayError(403, "Нет полномочий МФЦ")
        if kind == "tabnum" and valid:
            scope = "tabnum"
        elif kind in (None, "") and identifier in (None, ""):
            scope = None
        else:
            raise GatewayError(409, "Выберите табельный номер")
        matches = {r["role"] for r in eligible if r["identifier_type"] == scope}
        if len(matches)!=1:
            raise GatewayError(403, "Нет однозначно назначенных полномочий МФЦ")
        role = next(iter(matches))
        return dict(person="portal:"+str(uid), role=role, name="Администратор" if role=="admin" else "Сотрудник", user_id=uid, identifier=identifier)
