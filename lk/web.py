"""Веб-слой МФЦ. В portal_mode маршруты сотрудников не регистрируются. make_app(cfg) — aiohttp-приложение:
его можно запустить отдельно (run.py) или встроить в другое (app.add_subapp("/lk/", make_app(cfg)))."""
import asyncio
import json
import logging
import html
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import web

from . import apps, catalog, kug, rules
from .auth import Auth
from .gateway_auth import GatewayAuth, GatewayError, program_for_book, recordbook_key
from .catalog import LEVELS, STUDY_KINDS, Settings, clean_tpl
from .db import DB, now
from .egrul import Egrul
from .dadata_party import InvalidChoice, Unavailable
from .dadata_settings import DaDataSettings, SettingsError
from .onec import make_onec, OneCError, OneCUnavailable
from .orders import Denied, Invalid, Orders
from .onec_studyadditional import InquiryTypeError, valid_uid
from .workspace_auth import BINDING_COOKIE, COOKIE as WORKSPACE_COOKIE, WorkspaceAuth, workspace_http

log = logging.getLogger("lk.web")
STATIC = Path(__file__).resolve().parent.parent / "static"
COOKIE = "lk_s"


def J(data, status=200):
    return web.json_response(data, status=status, dumps=lambda x: json.dumps(x, ensure_ascii=False))


def _ip(r):
    return r.headers.get("X-Forwarded-For", r.remote or "").split(",")[-1].strip()


@web.middleware
async def mw(request, handler):
    # CSRF: изменяющие запросы — только с заголовком X-LK (чужой сайт не может его поставить без CORS)
    if request.method in ("POST", "PUT", "DELETE") and "/api/" in request.path and request.headers.get("X-LK") != "1":
        return J({"error": "Запрос отклонён"}, 403)
    try:
        resp = await handler(request)
    except Unavailable:
        resp = J({"error": "Справочник организаций временно недоступен. Повторите поиск позже."}, 503)
    except InvalidChoice:
        msg = "Не удалось подтвердить реквизиты. Выберите организацию или филиал заново."
        resp = J({"error": msg, "errors": {"org": msg}}, 422)
    except Invalid as e:
        resp = J({"error": "Проверьте поля формы", "errors": e.errors}, 422)
    except Denied as e:
        resp = J({"error": str(e)}, 403)
    except OneCUnavailable as e:
        log.warning("1C unavailable: %s", e)
        resp = J({"error": "1С сейчас недоступна. Попробуйте через несколько минут"}, 503)
    except OneCError as e:
        log.warning("1C: %s", e)
        resp = J({"error": "1С не приняла запрос. Обратитесь в МФЦ"}, 502)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("X-Frame-Options", "SAMEORIGIN")
    if "/api/" in request.path:
        h.setdefault("Cache-Control", "no-store")
    elif request.path.endswith((".html", "/")) or "." not in request.path.rsplit("/", 1)[-1]:
        h.setdefault("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                                "frame-src 'self' https:; base-uri 'none'; form-action 'self'")
    return resp


def make_app(cfg):
    portal_mode = bool(cfg.get("portal", {}).get("enabled"))
    staff_only = bool(cfg.get("staff_only")) and not portal_mode
    gateway_mode = bool(cfg.get("gateway", {}).get("enabled"))
    workspace_mode = bool(cfg.get("workspace_sso"))
    scoped_mode = gateway_mode or workspace_mode
    if gateway_mode and (portal_mode or staff_only or cfg.get("demo")):
        raise ValueError("Gateway SSO cannot be combined with legacy authentication")
    if workspace_mode and (not portal_mode or gateway_mode or cfg.get("demo")):
        raise ValueError("Workspace SSO requires portal authentication without Gateway SSO or demo")
    gateway = GatewayAuth(cfg["gateway"]) if gateway_mode else None
    workspace = WorkspaceAuth() if workspace_mode else None
    public = urlsplit(cfg.get("public_url") or "")
    public_origin = f"{public.scheme}://{public.netloc}"
    db = DB(cfg["data_dir"])
    onec = make_onec(cfg)
    st = Settings(db)
    if getattr(onec, "inquiry_types", None) is not None:
        onec.inquiry_types.settings = st
    eg = Egrul(cfg, db)
    dadata = DaDataSettings(cfg, eg)
    auth = Auth(cfg, db, onec)
    od = Orders(cfg, db, st, onec, eg)
    # Короткоживущие печатные представления предпросмотра, привязанные к студенту.
    # В production с несколькими worker-процессами требуется общее хранилище.
    print_pages = {}
    print_prefix = (cfg.get("base_path") or "").rstrip("/") + "/"

    def issue_print(person, markup):
        current = time.monotonic()
        for key, (expires, _, _) in list(print_pages.items()):
            if expires <= current:
                print_pages.pop(key, None)
        while len(print_pages) >= 128:
            print_pages.pop(next(iter(print_pages)))
        token = secrets.token_urlsafe(24)
        print_pages[token] = (current + 600, person, markup)
        return "api/print/preview/" + token

    def printable(markup, title):
        safe_title = html.escape(title, quote=True)
        css = html.escape(print_prefix + "static/app.css?v=20261029m", quote=True)
        script = html.escape(print_prefix + "static/print.js?v=1", quote=True)
        page = ('<!doctype html><html lang="ru"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>' + safe_title + '</title><link rel="stylesheet" href="' + css + '">'
                '<style>.print-toolbar{display:flex;align-items:center;gap:14px;'
                'padding:16px;background:#fff;border-bottom:1px solid #ddd}'
                '#sheet{display:block;position:static;background:#fff;padding:18px}'
                '#sheet .sheet{display:block;position:static;max-height:none;'
                'max-width:900px;margin:auto;overflow:visible;box-shadow:none}'
                '@media print{.print-toolbar{display:none!important}'
                '#sheet{padding:0!important}#sheet .sheet{margin:0;max-width:none}}'
                '</style></head><body>'
                '<div class="print-toolbar"><button id="print-trigger" type="button">'
                'Печать или сохранить в PDF</button><span>В окне печати выберите «Сохранить как PDF».</span></div>'
                '<div id="sheet"><div class="sheet"><div class="paper" id="printArea">' +
                markup + '</div></div></div><script src="' + script + '"></script></body></html>')
        response = web.Response(text=page, content_type="text/html")
        response.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'self' 'unsafe-inline'; "
                                                       "script-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'")
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @web.middleware
    async def scoped_mw(r, handler):
        base = (cfg.get("base_path") or "").rstrip("/")
        path = r.path[len(base):] if base and r.path.startswith(base + "/") else r.path
        if path == "/health" or (workspace_mode and path == "/portal-exchange" and r.method == "POST"):
            return await handler(r)
        try:
            if workspace:
                identity = await workspace.identity(r.app["workspace_http"], r.cookies.get(WORKSPACE_COOKIE),
                                                    r.cookies.get(BINDING_COOKIE))
            else:
                identity = gateway.identity(r.headers.get("X-Service-Token"))
            if identity["role"] == "student" and path.startswith("/api/"):
                # Для полномочий используем свежий ответ 1С, а не резервную копию карточки.
                if not onec.configured:
                    raise OneCUnavailable("Не настроен источник программ 1С")
                person = await onec.person(identity["person"])
                if person is None:
                    raise OneCUnavailable("1С не вернула подтверждение программы")
                identity["program"] = program_for_book(person, identity["identifier"])
                r["gateway_person"] = person
            r["gateway_user"] = identity
        except GatewayError as e:
            return J({"error": e.message}, e.status)
        resp = await handler(r)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    app = web.Application(middlewares=[mw, scoped_mw] if scoped_mode else [mw], client_max_size=(max(cfg["uploads"]["max_total_mb"], 10) + 2) * 1024 * 1024)
    app.update(cfg=cfg, db=db, onec=onec, settings=st, auth=auth, orders=od)
    if workspace_mode:
        app.cleanup_ctx.append(workspace_http)
    cookie_path = (cfg.get("base_path") or "").rstrip("/") + "/"

    def user(r, roles=None):
        u = r.get("gateway_user") if scoped_mode else auth.check(r.cookies.get(COOKIE))
        if not u:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "Войдите в личный кабинет"}), content_type="application/json")
        if portal_mode and not workspace_mode and u["role"] != "student":
            raise web.HTTPForbidden(text=json.dumps({"error": "Раздел доступен только студентам"}), content_type="application/json")
        if staff_only and u["role"] not in ("staff", "admin"):
            raise web.HTTPForbidden(text=json.dumps({"error": "Раздел только для сотрудников"}), content_type="application/json")
        if roles and u["role"] not in roles:
            raise web.HTTPForbidden(text=json.dumps({"error": "Нет доступа"}), content_type="application/json")
        if scoped_mode and u["role"] == "student" and r.match_info.get("id"):
            if not db.q("SELECT id FROM orders WHERE id=? AND person=? AND program=?", (int(r.match_info["id"]), u["person"], u["program"]), one=True):
                raise Denied("Заявка не найдена в выбранной зачётной книжке")
        return u

    def program_scope(u, requested=None):
        if not scoped_mode:
            return requested
        if u["role"] != "student" or (requested not in (None, "") and str(requested) != u["program"]):
            raise Denied("Выберите корректную зачётную книжку")
        return u["program"]

    def scoped(u, payload):
        if not scoped_mode:
            return payload
        if not isinstance(payload, dict):
            raise Invalid({"program": "Некорректная заявка"})
        return dict(payload, program=program_scope(u, payload.get("program")))

    def set_cookie(resp, tok):
        resp.set_cookie(COOKIE, tok, httponly=True, samesite="Lax", path=cookie_path,
                        secure=str(cfg.get("public_url", "")).startswith("https://"), max_age=cfg["auth"]["session_days"] * 86400)

    # ---------------- страницы ----------------
    async def enter(r):
        """Вход по одноразовой ссылке из 1С: …/enter?t=ТОКЕН."""
        u, err = await auth.by_token(r.query.get("t"), _ip(r))
        if not u:
            return web.Response(text=f"<!doctype html><meta charset=utf-8><p>{err}. <a href='./'>Войти по логину</a></p>",
                                content_type="text/html", status=403)
        if staff_only and u["role"] not in ("staff", "admin"):
            raise web.HTTPForbidden(text="Раздел только для сотрудников")
        resp = web.HTTPFound("./staff" if u["role"] in ("staff", "admin") else "./")
        set_cookie(resp, auth.start(u, _ip(r)))
        db.audit(u["person"], u["role"], "login", "по ссылке из 1С", _ip(r))
        raise resp

    # ---------------- доверенный вход из портала (только студенты) ----------------
    async def portal_enter(r):
        if not portal_mode:
            raise web.HTTPNotFound()
        from .portal_sso import SSOError, verify_and_consume
        try:
            identity = verify_and_consume(r.query.get("ticket", ""), cfg, db)
        except SSOError as e:
            log.warning("Portal SSO refused: %s", e)
            return web.Response(status=403, text="Недействительная или просроченная ссылка входа")
        tok = auth.start({"person": identity["person"], "name": identity["name"], "role": "student"}, _ip(r))
        db.audit(identity["person"], "student", "portal_sso", "", _ip(r))
        resp = web.HTTPFound("./")
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        set_cookie(resp, tok)
        raise resp

    async def portal_exchange(r):
        """Вход из окна личного кабинета платформы: билет приходит в заголовке Authorization (не в адресе, чтобы он не попал
        в журналы), в ответ ставится сессионная cookie. Заголовок X-Requested-With обязателен: чужой сайт не может его добавить."""
        if not portal_mode:
            raise web.HTTPNotFound()
        if not r.headers.get("X-Requested-With"):
            return J({"error": "Запрос отклонён"}, 403)
        head = r.headers.get("Authorization", "")
        ticket = head[7:].strip() if head[:7].lower() == "bearer " else ""
        if workspace:
            origin = r.headers.get("Origin")
            if origin and origin != public_origin:
                return J({"error": "Запрос отклонён"}, 403)
            try:
                identity, token, ttl = await workspace.exchange(r.app["workspace_http"], ticket,
                                                               r.cookies.get(BINDING_COOKIE))
            except GatewayError as e:
                return J({"error": e.message}, e.status)
            db.audit(identity["person"], identity["role"], "portal_sso", "exchange", _ip(r))
            resp = J({"ok": True})
            resp.headers["Cache-Control"] = "no-store"
            resp.set_cookie(WORKSPACE_COOKIE, token, httponly=True, samesite="Lax", path=cookie_path,
                            secure=public.scheme == "https", max_age=ttl)
            return resp
        from .portal_sso import SSOError, verify_and_consume
        try:
            identity = verify_and_consume(ticket, cfg, db)
        except SSOError as e:
            log.warning("Portal SSO refused: %s", e)
            return J({"error": "Недействительный или просроченный билет входа"}, 403)
        tok = auth.start({"person": identity["person"], "name": identity["name"], "role": "student"}, _ip(r))
        db.audit(identity["person"], "student", "portal_sso", "exchange", _ip(r))
        resp = J({"ok": True})
        resp.headers["Cache-Control"] = "no-store"
        set_cookie(resp, tok)
        return resp

    # ---------------- вход ----------------
    async def login(r):
        b = await r.json()
        u, err = await auth.login(b.get("login"), b.get("password"), _ip(r))
        if not u:
            return J({"error": err}, 401)
        if staff_only and u["role"] not in ("staff", "admin"):
            return J({"error": "Раздел только для сотрудников"}, 403)
        if u["role"] == "student":
            try:
                await od.person(u["person"])   # запасная копия данных из 1С — на случай, если 1С ненадолго недоступна
            except OneCError:
                pass
        resp = J({"ok": True, "role": u["role"]})
        set_cookie(resp, auth.start(u, _ip(r)))
        db.audit(u["person"], u["role"], "login", "", _ip(r))
        return resp

    async def logout(r):
        auth.stop(r.cookies.get(COOKIE))
        resp = J({"ok": True})
        resp.del_cookie(COOKIE, path=cookie_path)
        return resp

    async def me(r):
        u = user(r)
        out = {"role": u["role"], "name": u["name"], "demo": bool(cfg.get("demo")),
               "status": {k: list(v) for k, v in catalog.STATUS.items()}, "flows": catalog.FLOWS}
        if scoped_mode:
            out["gateway"] = True
        if u["role"] in ("staff", "admin"):
            out["assistant_url"] = cfg.get("assistant_url") or ""
            return J(out)
        s = st.all()
        p = r["gateway_person"] if scoped_mode else await od.person(u["person"])
        progs = od.programs(p, s)
        if scoped_mode:
            progs = [x for x in progs if str(x.get("id")) == u["program"]
                     and recordbook_key(x.get("book")) == recordbook_key(u["identifier"])]
            if len(progs) != 1:
                raise Denied("Не подтверждена выбранная зачётная книжка")
        for x in progs:     # у каждой программы (зачётной книжки) — свой набор услуг и свой подписант
            x["services"] = [c["id"] for c in st.for_student(p, x, s)]
            x["kinds"] = catalog.study_kinds(x["level"])
            x["signer"] = st.signer(x["level"], s, "ecp") if "ecp" in x["kinds"] else None
            x["call_article"] = catalog.CALL_ARTICLE.get(x["level"], "173")
        foreign = catalog.is_foreign(p)
        out.update({"person": {k: p.get(k) for k in ("fio", "email", "phone", "birth", "citizenship")}, "foreign": foreign,
                    "foreign_note": catalog.FOREIGN_NOTE if foreign else "", "foreign_apps_note": catalog.FOREIGN_APPS_NOTE if foreign else "",
                    "foreign_qty": catalog.FOREIGN_EXTRACT_QTY, "programs": progs,
                    "levels": LEVELS, "kinds": STUDY_KINDS, "limit": s["limit"], "keep_days": s["keep_days"], "need_days": s["need_days"],
                    "call_reasons": s["call_reasons"], "income_last": rules.income_last_month(__import__("datetime").date.today(), s["income_days"]),
                    "income_days": s["income_days"], "uploads": cfg["uploads"],
                    "services": st.services(s), "holidays": s["holidays"], "directions": s["directions"],
                    "forms": {x["t"]: {"fields": st.tpl(x["t"], s)["fields"]} for x in st.services(s) if x.get("app")}})
        return J(out)

    # ---------------- студент ----------------
    async def prikazy(r):
        u = user(r, ("student",))
        prog = program_scope(u, r.query.get("program"))
        p, _ = await od.program(u["person"], prog)
        foreign = catalog.is_foreign(p)
        items = [dict(x, allowed=catalog.extract_allowed(x, foreign)) for x in await od.prikazy(u["person"], prog)]
        return J({"items": items})

    async def orgs(r):
        user(r)
        return J({"items": await eg.search(r.query.get("q", ""))})

    async def preview(r):
        u = user(r, ("student",))
        markup = await od.preview(u, scoped(u, await r.json()))
        return J({"html": markup, "print_url": issue_print(u["person"], markup)})

    async def print_preview(r):
        u = user(r, ("student",))
        token = r.match_info["token"]
        entry = print_pages.get(token)
        if entry is None or entry[0] <= time.monotonic() or entry[1] != u["person"]:
            raise web.HTTPNotFound(text="Печатная версия устарела. Откройте её заново из ЛК.")
        return printable(entry[2], "Печатная версия МФЦ")

    async def print_order(r):
        u = user(r, ("student",))
        order_id = int(r.match_info["id"])
        return printable(await od.blank(u, order_id), "Документ МФЦ №" + str(order_id))

    async def read_form(r):
        """Заказ приходит как multipart: поле json + файлы files (для заявлений)."""
        if r.content_type.startswith("multipart/"):
            payload, files, rd = {}, [], await r.multipart()
            async for part in rd:
                if part.name == "json":
                    payload = json.loads(await part.text())
                elif part.name == "files" and part.filename:
                    files.append((part.filename, bytes(await part.read(decode=False))))
            return payload, files
        if r.content_type == "application/x-www-form-urlencoded":
            return json.loads((await r.post()).get("json") or "{}"), []
        return await r.json(), []

    async def orders_list(r):
        u = user(r, ("student",))
        return J({"items": od.list(u["person"], program_scope(u, r.query.get("program")))})

    async def order_create(r):
        u = user(r, ("student",))
        p, files = await read_form(r)
        return J({"order": await od.create(u, scoped(u, p), files)})

    async def order_one(r):
        u = user(r, ("student",))
        oid = int(r.match_info["id"])
        if r.method == "GET":
            return J({"order": od.get(u, oid)})
        p, files = await read_form(r)
        return J({"order": await od.update(u, oid, scoped(u, p), files, p.get("keep_files"))})

    async def order_cancel(r):
        u = user(r, ("student",))
        return J({"order": await od.cancel(u, int(r.match_info["id"]))})

    async def order_review(r):
        u = user(r, ("student",))
        b = await r.json()
        return J({"order": od.review(u, int(r.match_info["id"]), b.get("rating"), b.get("text"))})

    async def order_blank(r):
        u = user(r, ("student",))
        order_id = int(r.match_info["id"])
        return J({"html": await od.blank(u, order_id), "print_url": "api/print/orders/" + str(order_id)})

    async def order_doc(r):
        u = user(r, ("student",))
        data, ctype = await od.document(u, int(r.match_info["id"]))
        return web.Response(body=data, content_type=ctype.split(";")[0],
                            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote('Справка.pdf')}"})

    async def order_sig(r):
        u = user(r, ("student",))
        data, ctype = await od.signature(u, int(r.match_info["id"]))
        return web.Response(body=data, content_type=ctype.split(";")[0],
                            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote('Справка.sig')}"})

    async def order_file(r):
        u = user(r, ("student",) if scoped_mode else None)
        path, name = od.file_path(u, int(r.match_info["id"]), r.match_info["f"])
        return web.FileResponse(path, headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}"})

    async def notices(r):
        """Уведомления. С ?program= — только по заказам этой программы (и общие, без заказа)."""
        u = user(r, ("student",) if scoped_mode else None)
        prog = program_scope(u, r.query.get("program"))
        cond, args = "person=?", [u["person"]]
        if prog:
            cond += (" AND oid IN (SELECT id FROM orders WHERE person=? AND program=?)" if scoped_mode else " AND (oid IS NULL OR oid IN (SELECT id FROM orders WHERE person=? AND program=?))")
            args += [u["person"], prog]
        if r.method == "POST":
            db.x(f"UPDATE notices SET read=1 WHERE {cond}", tuple(args))
            return J({"ok": True})
        return J({"items": [dict(x) for x in db.q(f"SELECT * FROM notices WHERE {cond} ORDER BY id DESC LIMIT 50", tuple(args))]})

    # ---------------- сотрудник ----------------
    async def staff_orders(r):
        user(r, ("staff", "admin"))
        q = r.query
        items = od.staff_list(q.get("status") or None, q.get("svc") or None, (q.get("q") or "").strip() or None)
        if scoped_mode:
            fields = ("id", "onec_number", "title", "svc", "status", "status_text", "created", "updated", "sync", "comment")
            return J({"items": [{k: o.get(k) for k in fields} for o in items]})
        names = {x["person"]: json.loads(x["data"]).get("fio") for x in db.q("SELECT person, data FROM people")}
        for o in items:
            o["fio"] = names.get(o["person"], "")
        return J({"items": items})

    async def staff_reviews(r):
        user(r, ("staff", "admin"))
        return J(od.reviews())

    async def dadata_api(r):
        u = user(r, ("admin",))
        if r.method in ("GET", "HEAD"):
            return J(dadata.status())
        if not (r.secure or str(cfg.get("public_url", "")).startswith("https://")):
            return J({"error": "Для передачи ключа требуется HTTPS."}, 403)
        if r.content_type != "application/json":
            return J({"error": "Ожидается JSON."}, 415)
        if r.content_length is None or r.content_length > 2048:
            return J({"error": "Проверьте размер запроса."}, 400)
        try:
            body = json.loads(await r.read())
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict) or set(body) - {"token"}:
            return J({"error": "Проверьте формат запроса."}, 400)
        action = r.match_info["action"]
        try:
            result = await dadata.verify(body.get("token", ""), action == "save")
        except SettingsError as exc:
            db.audit(u["person"], u["role"], "dadata_" + action, "error", _ip(r))
            return J({"error": str(exc)}, 422)
        db.audit(u["person"], u["role"], "dadata_" + action, "ok", _ip(r))
        return J(result)

    async def staff_inquiry_types(r):
        """Каталог видов заявлений из 1С и его сопоставления, только для администратора."""
        u = user(r, ("admin",))
        source = getattr(onec, "inquiry_types", None)
        if source is None:
            return J({"error": "Не настроено подключение MFC_STUDY_AD_WSDL."}, 409)
        allowed = {"call", "study:gerb", "study:ecp", "study:umu"}
        mapping = db.setting("inquiry_type_uids") or {}
        if not isinstance(mapping, dict):
            mapping = {}
        if r.method == "POST":
            if r.content_type != "application/json" or r.content_length is None or r.content_length > 1024:
                return J({"error": "Проверьте формат запроса."}, 400)
            try:
                body = await r.json()
            except (ValueError, UnicodeError):
                return J({"error": "Некорректный JSON."}, 400)
            if not isinstance(body, dict) or set(body) != {"program", "service", "uid"}:
                return J({"error": "Проверьте поля запроса."}, 422)
            program, service = str(body["program"]).strip(), str(body["service"])
            if service not in allowed or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", program):
                return J({"error": "Укажите корректные программу и услугу."}, 422)
            selected = str(body["uid"]).strip()
            if selected:
                try:
                    uid = valid_uid(selected)
                except InquiryTypeError:
                    return J({"error": "Некорректный вид справки."}, 422)
                types = await source.types_for(program)
                if uid not in {t.uid for t in types}:
                    return J({"error": "Выбранный вид отсутствует среди доступных в 1С для этой программы."}, 422)
                mapping[service] = uid
            else:
                # Пустое значение означает автоматический выбор, даже если
                # в старом .env ещё сохранён MFC_ONEC_TYPE_UIDS.
                mapping[service] = ""
            db.set_setting("inquiry_type_uids", mapping)
            db.audit(u["person"], u["role"], "inquiry_types", service, _ip(r))
            return J({"ok": True, "mapping": mapping})
        books = list(dict.fromkeys(str(x["program"]) for x in
                                   db.q("SELECT program FROM orders ORDER BY id DESC LIMIT 100")))
        response = {"mapping": mapping, "books": books, "items": [], "recommended": {}}
        program = r.query.get("program", "").strip()
        if program:
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", program):
                return J({"error": "Некорректный код зачётной книги."}, 422)
            types = await source.types_for(program)
            response["items"] = [{"uid": t.uid, "name": t.name, "code": t.code,
                                  "predefined": t.predefined} for t in types]
            for key in ("call", "study:gerb"):
                try:
                    response["recommended"][key] = source.select(key, types)
                except InquiryTypeError:
                    response["recommended"][key] = None
        return J(response)

    async def staff_settings(r):
        u = user(r, ("staff", "admin"))
        if r.method == "GET":
            s = st.all()
            return J({"settings": s, "services": st.services(s), "levels": LEVELS, "access_cols": catalog.ACCESS_COLS,
                      "signer_groups": catalog.SIGNER_GROUPS, "signer_docs": catalog.SIGNER_DOCS, "group_docs": catalog.GROUP_DOCS, "locked": {"call": sorted(catalog.NO_CALL)}, "auto": apps.AUTO, "types": apps.TYPES,
                      "defaults": {t: apps.default(t) for t in apps.TPL}, "can_edit": u["role"] == "admin",
                      "tpls": {x["t"]: st.tpl(x["t"], s) for x in st.services(s) if x.get("app")}})
        if u["role"] != "admin":
            return J({"error": "Менять настройки может администратор МФЦ"}, 403)
        b = await r.json()
        key, val = b.get("key"), b.get("value")
        try:
            if key == "signers":
                val = {g: {d: {"fio": str(x.get("fio", ""))[:120], "fio_full": str(x.get("fio_full", ""))[:160],
                               "pos": str(x.get("pos", ""))[:300]} for d, x in v.items() if d in catalog.SIGNER_DOCS}
                       for g, v in val.items() if g in catalog.SIGNER_GROUPS}
            elif key == "access":
                ids = {x["id"] for x in st.services()}
                val = {k: [l for l in v if l in catalog.ACCESS_COLS] for k, v in val.items() if k in ids}
            elif key == "forms":
                titles = {x["t"] for x in st.services() if x.get("app")}
                val = {t: clean_tpl(v) for t, v in val.items() if t in titles}
            elif key == "extra":
                val = [{"id": str(x.get("id") or catalog.new_extra_id())[:20], "t": str(x["t"]).strip()[:200]} for x in val
                       if str(x.get("t", "")).strip().lower().startswith("заявлени")]
            elif key == "holidays":
                import re as _re
                val = sorted({d for d in (str(x).strip() for x in val) if _re.fullmatch(r"\d{4}-\d\d-\d\d", d)})
            elif key in ("limit", "keep_days", "need_days", "income_days"):
                val = int(val)
                lo, hi = {"limit": (1, 3), "keep_days": (0, 90), "need_days": (0, 10), "income_days": (0, 7)}[key]
                if not lo <= val <= hi:
                    raise ValueError(f"значение от {lo} до {hi}")
            else:
                raise ValueError("неизвестная настройка")
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            return J({"error": f"Не сохранено: {e}"}, 422)
        st.save(key, val)
        db.audit(u["person"], u["role"], "settings", key, _ip(r))
        return J({"ok": True})

    async def staff_kug(r):
        """Календарный учебный график: что загружено (GET) и загрузка нового файла .xlsx/.csv (POST, администратор)."""
        u = user(r, ("staff", "admin"))
        if r.method == "POST":
            if u["role"] != "admin":
                return J({"error": "Загружать график может администратор МФЦ"}, 403)
            _, files = await read_form(r)
            if not files:
                return J({"error": "Выберите файл графика (.xlsx или .csv)"}, 422)
            name, data = files[0]
            if len(data) > 10 * 1024 * 1024:
                return J({"error": "Файл больше 10 МБ"}, 422)
            try:
                groups, warn, n = kug.parse(data, name)
            except kug.KugError as e:
                return J({"error": str(e)}, 422)
            st.save("kug", {"file": name[:200], "at": now(), "by": u.get("name") or u["person"], "rows": n, "groups": groups})
            db.audit(u["person"], u["role"], "kug_upload", f"{name}: {n} строк, {len(groups)} групп", _ip(r))
            return J({"ok": True, "rows": n, "groups": len(groups), "warnings": warn[:50], "warn_total": len(warn)})
        k = st.all().get("kug") or {}
        return J({"file": k.get("file"), "at": k.get("at"), "by": k.get("by"), "rows": k.get("rows", 0),
                  "groups": {g: v for g, v in sorted((k.get("groups") or {}).items())}})

    async def staff_kug_template(r):
        user(r, ("staff", "admin"))
        return web.Response(body=kug.template_xlsx(), headers={
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Content-Disposition": "attachment; filename*=UTF-8''KUG_shablon.xlsx"})

    async def staff_sync(r):
        user(r, ("staff", "admin"))
        sent, changed = await od.sync()
        return J({"sent": sent, "changed": changed})

    async def staff_demo(r):
        """Только демо: «1С» двигает статус заявки, ЛК подтягивает."""
        u = user(r, ("staff", "admin"))
        if not cfg.get("demo"):
            return J({"error": "Только в демо-режиме"}, 403)
        b = await r.json()
        o = od._get(int(b["id"]))
        # Local demonstration: never call or mutate the external 1C service.
        from . import catalog
        flow = catalog.FLOWS[catalog.flow_of(o)]
        target = b.get("to")
        if target not in (None, "", "need", "rej"):
            return J({"error": "Недопустимый статус"}, 400)
        if target in ("need", "rej"):
            if o["status"] not in ("need", "rej"):
                o["data"]["_demo_prev"] = o["status"]
            status = target
            comment = (b.get("comment") or ("Уточните данные заявки." if target == "need" else "Заявка отклонена.")).strip()[:1000]
        else:
            current = o["data"].get("_demo_prev", flow[0]) if o["status"] == "need" else o["status"]
            idx = flow.index(current) if current in flow else -1
            status = flow[min(idx + 1, len(flow) - 1)]
            comment = ""
        o["data"]["_demo_local"] = True
        od.db.x("UPDATE orders SET data=? WHERE id=?", (json.dumps(o["data"], ensure_ascii=False), o["id"]))
        if status != o["status"] or comment != (o.get("comment") or ""):
            od._set_status(o, status, comment)
            if status in ("need", "rej", "ready", "signed", "done"):
                od.notice(o["person"], f"Демо: {catalog.STATUS[status][0]} — {o['title']}", comment or "Статус заявки изменён в режиме симуляции.", o["id"])
        db.audit(u["person"], u["role"], "demo_status", f"№{o['id']} → {status}")
        result = od.view(od._get(o["id"]))
        return J({"ok": True, "order": result, "final": result["final"]})

    async def health(r):
        q = db.q("SELECT COUNT(*) n FROM orders WHERE sync!='sent'", one=True)["n"]
        return J({"ok": True, "onec": onec.configured, "queue": q, "demo": bool(cfg.get("demo"))})

    R = app.router
    async def staff_gateway_page(r):
        user(r, ("staff", "admin"))
        html = (STATIC / "staff.html").read_text(encoding="utf-8").replace("<body>", '<body data-gateway="true">')
        return web.Response(text=html, content_type="text/html")
    async def admin_gateway_page(r):
        user(r, ("admin",))
        return await staff_gateway_page(r)
    async def gateway_root(r):
        u = user(r)
        if u["role"] == "student":
            return await await_page("index.html")(r)
        raise web.HTTPFound("./admin" if u["role"] == "admin" else "./staff")
    if scoped_mode:
        R.add_get("/", gateway_root)
        R.add_get("/staff", staff_gateway_page)
        R.add_get("/admin", admin_gateway_page)
    else:
        R.add_get("/", await_page("staff.html" if staff_only else "index.html"))
    if not portal_mode and not scoped_mode:
        async def admin_page(r):
            user(r, ("admin",))
            return await await_page("staff.html")(r)
        R.add_get("/admin", admin_page)
        R.add_get("/staff", await_page("staff.html"))
        R.add_get("/enter", enter)
    elif portal_mode:
        if not workspace_mode:
            R.add_get("/portal-enter", portal_enter)
        R.add_post("/portal-exchange", portal_exchange)
    R.add_get("/health", health)
    if not portal_mode and not scoped_mode:
        R.add_post("/api/login", login)
    if not scoped_mode:
        R.add_post("/api/logout", logout)
    R.add_get("/api/me", me)
    R.add_get("/api/prikazy", prikazy)
    R.add_get("/api/orgs", orgs)
    R.add_post("/api/preview", preview)
    R.add_get("/api/print/preview/{token}", print_preview)
    R.add_get("/api/print/orders/{id:\\d+}", print_order)
    R.add_get("/api/orders", orders_list)
    R.add_post("/api/orders", order_create)
    R.add_get("/api/orders/{id:\\d+}", order_one)
    R.add_post("/api/orders/{id:\\d+}", order_one)
    R.add_post("/api/orders/{id:\\d+}/cancel", order_cancel)
    R.add_post("/api/orders/{id:\\d+}/review", order_review)
    R.add_get("/api/orders/{id:\\d+}/blank", order_blank)
    R.add_get("/api/orders/{id:\\d+}/document", order_doc)
    R.add_get("/api/orders/{id:\\d+}/signature", order_sig)
    R.add_get("/api/orders/{id:\\d+}/files/{f}", order_file)
    R.add_get("/api/notices", notices)
    R.add_post("/api/notices", notices)
    if not portal_mode or workspace_mode:
        R.add_get("/api/staff/orders", staff_orders)
        R.add_get("/api/staff/reviews", staff_reviews)
        R.add_get("/api/staff/dadata", dadata_api)
        R.add_post("/api/staff/dadata/{action:check|save}", dadata_api)
        R.add_get("/api/staff/inquiry-types", staff_inquiry_types)
        R.add_post("/api/staff/inquiry-types", staff_inquiry_types)
        R.add_get("/api/staff/settings", staff_settings)
        R.add_post("/api/staff/settings", staff_settings)
        R.add_post("/api/staff/sync", staff_sync)
        R.add_get("/api/staff/kug", staff_kug)
        R.add_post("/api/staff/kug", staff_kug)
        R.add_get("/api/staff/kug/template", staff_kug_template)
        if not scoped_mode:
            R.add_post("/api/staff/demo", staff_demo)
    R.add_static("/static/", STATIC, append_version=True)

    async def background(app):
        async def loop():
            n = 0
            while True:
                try:
                    if not scoped_mode and n % max(1, cfg["auth"]["import_every_min"] * 60 // cfg["onec"]["sync_every_sec"]) == 0:
                        await auth.import_accounts()
                    if not staff_only or cfg.get("staff_background_sync", False):
                        await od.sync()
                except Exception:  # noqa
                    log.exception("sync")
                n += 1
                await asyncio.sleep(cfg["onec"]["sync_every_sec"])
        t = asyncio.create_task(loop())
        yield
        t.cancel()
        await eg.close()
        await onec.close()
    app.cleanup_ctx.append(background)
    return app


def await_page(name):
    async def h(r):
        return web.FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})
    return h
