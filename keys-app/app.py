"""Collects Databricks tokens from a class: student form, submissions list and admin page."""

import asyncio
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

import databricks
import log
import mail
from store import EmailTaken, Store

HERE = Path(__file__).parent
EMAIL = re.compile(r"[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}")
TOKEN = re.compile(r"[\x21-\x7e]{20,500}")
VIENNA = ZoneInfo("Europe/Vienna")

STATUS = {
    databricks.WORKING: "Works",
    databricks.LIMITED: "Limited permissions",
    databricks.UNCHECKED: "Not checked yet",
    databricks.REJECTED: "Rejected by Databricks",
    databricks.NO_WORKSPACE: "Workspace not found",
}

templates = Jinja2Templates(HERE / "templates")
templates.env.filters["when"] = lambda iso: (
    datetime.fromisoformat(iso).astimezone(VIENNA).strftime("%-d %b, %H:%M")
)
templates.env.globals["STATUS"] = STATUS


class SecurityHeaders:
    HEADERS = {  # noqa: RUF012
        b"cache-control": b"no-store",
        b"referrer-policy": b"no-referrer",
        b"x-robots-tag": b"noindex, nofollow",
        b"x-content-type-options": b"nosniff",
        b"x-frame-options": b"DENY",
        b"strict-transport-security": b"max-age=31536000",
        b"content-security-policy": b"default-src 'none'; style-src 'self'; script-src 'self'; font-src 'self';"
        b" img-src 'self' data:; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    }

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(self.HEADERS)
        if "/static/" in scope["path"]:
            headers[b"cache-control"] = b"public, max-age=3600"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                kept = [(k, v) for k, v in message["headers"] if k.lower() not in headers]
                message["headers"] = kept + list(headers.items())
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _secret(name: str) -> str:
    value = os.environ.get(name, "")
    if len(value) < 24:
        raise RuntimeError(f"{name} must be set to at least 24 characters")
    return value


async def _form(request: Request) -> dict[str, str]:
    form = await request.form(max_files=0, max_fields=10)
    return {k: v.strip() for k, v in form.items() if isinstance(v, str)}


async def _validate(data: dict[str, str], current_token: str | None = None) -> tuple[dict, dict]:
    """Return (clean values, errors by field). A blank token keeps the current one."""
    errors = {}
    email = data.get("email", "").lower()
    if not EMAIL.fullmatch(email) or len(email) > 200:
        errors["email"] = "Enter a full email address, like name@student.ceu.edu."
    host = databricks.parse_host(data.get("host", ""))
    if not host:
        errors["host"] = (
            "Copy the address from your browser while you are in your workspace. It looks like https://dbc-1234abcd-5678.cloud.databricks.com."
        )
    token = data.get("token", "") or current_token or ""
    if not TOKEN.fullmatch(token):
        errors["token"] = "Paste the whole token. It usually starts with dapi and has no spaces."
    status = None
    log.event(
        "form_received",
        # Students paste tokens into the wrong field, so log odd values by shape only.
        email=email if EMAIL.fullmatch(email) else log.shape(data.get("email", "")),
        workspace=host or log.shape(data.get("host", "")),
        token=log.shape(data["token"]) if data.get("token") else "left empty",
        invalid=sorted(errors),
    )
    if not errors:
        status = await databricks.check_token(host, token)
        if status == databricks.NO_WORKSPACE:
            errors["host"] = (
                "There is no workspace at this address. Check it against your browser's address bar."
            )
        elif status == databricks.REJECTED:
            errors["token"] = (
                "Databricks rejected this token for this workspace. Create a new one and paste it here."
            )
    log.event("form_checked", accepted=not errors, key_status=status, errors=errors)
    return {"email": email, "host": host, "token": token, "status": status}, errors


def create_app() -> Starlette:
    form_secret, list_secret, admin_secret = (
        _secret(f"DE2_{name}_SECRET") for name in ("FORM", "LIST", "ADMIN")
    )
    if len({form_secret, list_secret, admin_secret}) != 3:
        raise RuntimeError("The three URL secrets must differ")
    public_url = os.environ["DE2_PUBLIC_URL"].rstrip("/")
    admin_host = os.environ["DE2_ADMIN_HOST"]
    admin_base = f"/de2-admin/{admin_secret}"
    data_dir = Path(os.environ.get("DE2_DATA_DIR", "data"))
    encryption_key = os.environ["DE2_ENCRYPTION_KEY"]
    log.setup(data_dir, [form_secret, list_secret, admin_secret, encryption_key])
    store = Store(data_dir / "keys.db", encryption_key)
    log.event("started", entries=len(store.all()), public_url=public_url, admin_host=admin_host)

    def require(request: Request, expected: str) -> None:
        if not secrets.compare_digest(request.path_params["secret"].encode(), expected.encode()):
            log.event("wrong_secret_link", expected_length=len(expected))
            raise HTTPException(404)

    def require_admin(request: Request) -> None:
        require(request, admin_secret)
        if request.url.hostname != admin_host:
            log.event("admin_on_wrong_host")
            raise HTTPException(404)

    def require_entry(request: Request) -> dict:
        entry = store.get(request.path_params["id"])
        if not entry:
            log.event("entry_not_found", entry=request.path_params["id"])
            raise HTTPException(404)
        log.bind(entry=entry["id"], student=entry["email"])
        return entry

    def require_student(request: Request) -> dict:
        entry = store.by_edit_token(request.path_params["secret"])
        if not entry:
            log.event("unknown_personal_link")
            raise HTTPException(404)
        log.bind(entry=entry["id"], student=entry["email"])
        return entry

    def page(request: Request, name: str, status_code: int = 200, **context):
        # The admin page lives on another hostname, where only /de2-admin reaches this app.
        static = "/de2-admin/static" if request.url.path.startswith("/de2-admin/") else "/static"
        return templates.TemplateResponse(
            request, name, context | {"static": static}, status_code=status_code
        )

    def log_change(who: str, before: dict, after: dict, new_token: bool) -> None:
        changed = {k: [before[k], after[k]] for k in ("email", "host", "status") if before[k] != after[k]}
        log.event("key_changed", by=who, changed=changed, new_token=new_token)

    # Students

    async def submit(request: Request):
        require(request, form_secret)
        if request.method == "GET":
            return page(request, "form.html", values={}, errors={})
        data = await _form(request)
        taken = {
            "email": "A key is already handed in for this email. Open your personal link to change it, or ask Zoltan for a new link."
        }
        if store.email_exists(data.get("email", "").lower()):
            errors = taken
            log.event("email_already_used", email=data["email"].lower())
        else:
            clean, errors = await _validate(data)
        if not errors:
            try:
                edit_token = store.add(**clean)
                log.event(
                    "key_added", student=clean["email"], workspace=clean["host"], key_status=clean["status"]
                )
                mailed = await mail.send_link(clean["email"], f"{public_url}/me/{edit_token}", clean["host"])
                return RedirectResponse(f"/me/{edit_token}?saved=new{'&mailed=1' if mailed else ''}", 303)
            except EmailTaken:
                errors = taken
                log.event("email_already_used", email=clean["email"])
        return page(request, "form.html", 422, values=data, errors=errors)

    async def edit(request: Request):
        edit_token = request.path_params["secret"]
        entry = require_student(request)
        link, values, errors = f"{public_url}/me/{edit_token}", entry, {}
        if request.method == "POST":
            data = await _form(request)
            data["email"] = entry["email"]  # only the admin can change the email
            clean, errors = await _validate(data, store.decrypt(entry))
            if not errors:
                store.update(entry["id"], **clean)
                log_change("student", entry, clean, bool(data.get("token")))
                return RedirectResponse(f"/me/{edit_token}?saved=changes", 303)
            values = entry | {"host": data.get("host", "")}
        return page(
            request,
            "edit.html",
            422 if errors else 200,
            entry=entry,
            values=values,
            errors=errors,
            link=link,
            saved=request.query_params.get("saved"),
            mailed=request.query_params.get("mailed"),
        )

    async def edit_delete(request: Request):
        entry = require_student(request)
        store.delete(entry["id"])
        log.event("key_deleted", by="student")
        return page(
            request,
            "message.html",
            title="Key deleted",
            text="Your token is gone from this app. Revoke it in Databricks too, under Settings, Developer, Access tokens.",
        )

    # Submissions list: never contains tokens

    async def submissions(request: Request):
        require(request, list_secret)
        entries = [{k: e[k] for k in ("email", "host", "status", "updated_at")} for e in store.all()]
        return page(request, "list.html", entries=entries)

    # Admin

    def admin_page(request: Request, status_code: int = 200, **context):
        return page(request, "admin.html", status_code, entries=store.all(), base=admin_base, **context)

    async def admin(request: Request):
        require_admin(request)
        return admin_page(request, done=request.query_params.get("done"))

    async def admin_update(request: Request):
        require_admin(request)
        entry = require_entry(request)
        data = await _form(request)
        clean, errors = await _validate(data, store.decrypt(entry))
        if not errors:
            try:
                store.update(entry["id"], **clean)
                log_change("admin", entry, clean, bool(data.get("token")))
                return RedirectResponse(f"{admin_base}?done=saved", 303)
            except EmailTaken:
                log.event("email_already_used", email=clean["email"])
                errors = {"email": "Another entry already uses this email."}
        return admin_page(
            request, 422, problem=f"{entry['email']} was not changed. " + " ".join(errors.values())
        )

    async def admin_reveal(request: Request):
        require_admin(request)
        token = store.decrypt(require_entry(request))
        log.event("token_shown")
        return JSONResponse({"token": token})

    async def admin_new_link(request: Request):
        require_admin(request)
        entry = require_entry(request)
        link = f"{public_url}/me/{store.reset_edit_token(entry['id'])}"
        log.event("personal_link_replaced")
        return admin_page(request, new_link=link, new_link_for=entry["email"])

    async def admin_delete(request: Request):
        require_admin(request)
        store.delete(require_entry(request)["id"])
        log.event("key_deleted", by="admin")
        return RedirectResponse(f"{admin_base}?done=deleted", 303)

    async def admin_delete_all(request: Request):
        require_admin(request)
        if (await _form(request)).get("confirm", "").lower() != "delete all":
            return admin_page(request, 422, problem="Nothing was deleted. Type “delete all” to confirm.")
        count = len(store.all())
        store.delete_all()
        log.event("all_keys_deleted", count=count)
        return RedirectResponse(f"{admin_base}?done=deleted-all", 303)

    async def admin_recheck(request: Request):
        require_admin(request)
        limit = asyncio.Semaphore(8)

        async def recheck(entry):
            async with limit:
                status = await databricks.check_token(entry["host"], store.decrypt(entry))
                store.set_status(entry, status)
                log.event("key_rechecked", student=entry["email"], before=entry["status"], after=status)

        await asyncio.gather(*(recheck(e) for e in store.all()))
        return RedirectResponse(f"{admin_base}?done=checked", 303)

    async def admin_export(request: Request):
        require_admin(request)
        log.event("tokens_exported", count=len(store.all()))
        text = "\n".join(
            f"[{e['email']}]\nhost  = https://{e['host']}\ntoken = {store.decrypt(e)}\n" for e in store.all()
        )
        return PlainTextResponse(
            text, headers={"Content-Disposition": 'attachment; filename="de2-students.databrickscfg"'}
        )

    # Everything else

    async def client_log(request: Request):
        """What happened in the browser: copy clicks and script errors."""
        data = await _form(request)
        if data.get("what") in {"copied", "copy_failed", "script_error"}:
            log.event(
                "browser",
                what=data["what"],
                page=data.get("page", "")[:40],
                detail=data.get("detail", "")[:300],
            )
        return PlainTextResponse("", 204)

    async def health(request: Request):
        return PlainTextResponse("ok")

    async def robots(request: Request):
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    async def home(request: Request):
        return page(
            request,
            "message.html",
            title="Data Engineering 2",
            text="Use the link you got in class to hand in your Databricks key.",
        )

    async def http_error(request: Request, exc: HTTPException):
        if exc.status_code != 404:
            return PlainTextResponse(exc.detail, exc.status_code, headers=exc.headers)
        return page(
            request,
            "message.html",
            404,
            title="This link doesn't work",
            text="Check that you copied all of it. If you lost your personal link, ask Zoltan for a new one.",
        )

    admin_path = "/de2-admin/{secret}"
    entry_path = admin_path + "/{id:int}"
    app = Starlette(
        routes=[
            Route("/", home),
            Route("/health", health),
            Route("/robots.txt", robots),
            Mount("/static", StaticFiles(directory=HERE / "static")),
            Mount("/de2-admin/static", StaticFiles(directory=HERE / "static")),
            Route("/client-log", client_log, methods=["POST"]),
            Route("/de2-admin/client-log", client_log, methods=["POST"]),
            Route("/hand-in/{secret}", submit, methods=["GET", "POST"]),
            Route("/me/{secret}", edit, methods=["GET", "POST"]),
            Route("/me/{secret}/delete", edit_delete, methods=["POST"]),
            Route("/submissions/{secret}", submissions),
            Route(admin_path, admin),
            Route(admin_path + "/recheck", admin_recheck, methods=["POST"]),
            Route(admin_path + "/export", admin_export, methods=["POST"]),
            Route(admin_path + "/delete-all", admin_delete_all, methods=["POST"]),
            Route(entry_path, admin_update, methods=["POST"]),
            Route(entry_path + "/reveal", admin_reveal, methods=["POST"]),
            Route(entry_path + "/new-link", admin_new_link, methods=["POST"]),
            Route(entry_path + "/delete", admin_delete, methods=["POST"]),
        ],
        exception_handlers={HTTPException: http_error},
    )
    app.add_middleware(SecurityHeaders)
    app.add_middleware(log.RequestLog)
    app.state.store = store
    return app
