"""Collects Databricks tokens from a class: student form, submissions list and admin page."""

import asyncio
import base64
import binascii
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

import databricks
import github
import labs
import log
import mail
import review
import verify
from labs import VIENNA
from store import EmailTaken, Store

HERE = Path(__file__).parent
EMAIL = re.compile(r"[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}")
MAX_WRONG_PASSWORDS, LOCK_SECONDS = 10, 15 * 60
TOKEN = re.compile(r"[\x21-\x7e]{20,500}")

STATUS = {
    databricks.WORKING: "Works",
    databricks.LIMITED: "Missing permissions",
    databricks.UNCHECKED: "Not checked yet",
    databricks.REJECTED: "Rejected by Databricks",
    databricks.NO_WORKSPACE: "Workspace not found",
    databricks.DELETED: "Deleted by the student",
}

templates = Jinja2Templates(HERE / "templates")
templates.env.filters["when"] = lambda iso: (
    datetime.fromisoformat(iso).astimezone(VIENNA).strftime("%-d %b, %H:%M")
)
templates.env.filters["deadline"] = lambda local: datetime.fromisoformat(local).strftime("%A %-d %B, %H:%M")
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
    form = await request.form(max_files=0, max_fields=20)
    return {k: v.strip() for k, v in form.items() if isinstance(v, str)}


async def _validate(
    data: dict[str, str], current_token: str | None = None, strict: bool = True
) -> tuple[dict, dict]:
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
        elif status == databricks.LIMITED and strict:
            errors["token"] = (
                "This token can't open and run your notebooks. Create a new one with the scopes workspace and jobs."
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
    admin_user, admin_password = (
        os.environ.get("DE2_ADMIN_USER", ""),
        os.environ.get("DE2_ADMIN_PASSWORD", ""),
    )
    data_dir = Path(os.environ.get("DE2_DATA_DIR", "data"))
    encryption_key = os.environ["DE2_ENCRYPTION_KEY"]
    known = [form_secret, list_secret, admin_secret, encryption_key, admin_password]
    known.append(os.environ.get("DE2_ANTHROPIC_API_KEY"))
    log.setup(data_dir, [value for value in known if value])
    store = Store(data_dir / "keys.db", encryption_key)
    log.event("started", entries=len(store.all()), public_url=public_url, admin_host=admin_host)

    def require(request: Request, expected: str) -> None:
        if not secrets.compare_digest(request.path_params["secret"].encode(), expected.encode()):
            log.event("wrong_secret_link", expected_length=len(expected))
            raise HTTPException(404)

    def admin_base(request: Request) -> str:
        """The admin page has two addresses: a secret one, and /admin with a password."""
        return f"/de2-admin/{admin_secret}" if "secret" in request.path_params else "/admin"

    wrong_passwords: dict[str, list[float]] = {}

    def require_password(request: Request) -> None:
        if not (admin_user and admin_password):
            raise HTTPException(404)
        ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?")
        now = time.monotonic()
        for other in [k for k, times in wrong_passwords.items() if times[-1] < now - LOCK_SECONDS]:
            del wrong_passwords[other]
        if len(wrong_passwords.get(ip, [])) >= MAX_WRONG_PASSWORDS:
            log.event("admin_login_locked")
            raise HTTPException(429, "Too many wrong passwords. Try again in 15 minutes.")
        kind, _, value = request.headers.get("authorization", "").partition(" ")
        try:
            given = base64.b64decode(value, validate=True) if kind.lower() == "basic" else b""
        except binascii.Error:
            given = b""
        if not secrets.compare_digest(given, f"{admin_user}:{admin_password}".encode()):
            if value:  # a browser's first request has no password yet
                wrong_passwords.setdefault(ip, []).append(now)
                log.event("admin_wrong_password")
            raise HTTPException(
                401,
                "Log in to see this page.",
                {"WWW-Authenticate": 'Basic realm="DE2 admin", charset="UTF-8"'},
            )
        wrong_passwords.pop(ip, None)
        # A browser sends the password by itself, also when another website posts here.
        if request.method == "POST" and request.headers.get("sec-fetch-site") != "same-origin":
            log.event("admin_post_from_elsewhere")
            raise HTTPException(403, "Open the admin page and try again from there.")

    def require_admin(request: Request) -> None:
        if request.url.hostname != admin_host:
            log.event("admin_on_wrong_host")
            raise HTTPException(404)
        if "secret" in request.path_params:
            require(request, admin_secret)
        else:
            require_password(request)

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

    # Checks run in the background, so a student can close the page.
    running: set[asyncio.Task] = set()

    def start_check(entry: dict, check_id: int) -> None:
        task = asyncio.create_task(verify.check(store, entry, check_id))
        running.add(task)
        task.add_done_callback(running.discard)

    @asynccontextmanager
    async def lifespan(_):
        for c in store.checks():
            if c["status"] != "running":
                continue
            entry = store.get(c["entry_id"])
            if c["run_id"] and not c["dropped"] and entry:
                log.event("check_resumed", check=c["id"])
                start_check(entry, c["id"])
            else:
                store.update_check(
                    c["id"], status="failed", stage="We restarted the app during this check. Start it again."
                )
        yield

    handing_in: set[tuple[int, int]] = set()

    def weeks_of(entry: dict) -> list[dict]:
        done = store.handins(entry["id"]).get(entry["id"], {})
        checks, ready = store.checks(entry["id"]), store.originals() if review.available() else {}
        repos = store.repos(entry["id"])
        mine = {w: [c for c in checks if c["week"] == w] for w in done}
        return [
            c
            | {
                "handin": done.get(c["week"]),
                "open": labs.is_open(c["deadline"], c["week"] in done),
                "past": labs.is_past(c["deadline"]),
                "check": next(iter(mine.get(c["week"], [])), None),
                "report": next((m for m in mine.get(c["week"], []) if m["status"] == "done"), None),
                "repo": repos.get(c["week"]),
                "wants_repo": any(
                    verify.is_git_lab(lab["name"]) for lab in done.get(c["week"], {}).get("labs", [])
                ),
                "can_check": c["week"] in done and c["week"] in ready,
                "checks_left": verify.CHECKS_PER_WEEK
                - sum(m["status"] in ("done", "running") for m in mine.get(c["week"], [])),
            }
            for c in store.courses()
            if c["folder"]
        ]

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

    async def edit(request: Request, problem: dict | None = None):
        edit_token = request.path_params["secret"]
        entry = require_student(request)
        link, values, errors = f"{public_url}/me/{edit_token}", entry, {}
        if request.method == "POST" and not problem:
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
            422 if errors or problem else 200,
            entry=entry,
            weeks=weeks_of(entry),
            handed_in=request.query_params.get("handed-in"),
            problem=problem,
            values=values,
            errors=errors,
            link=link,
            saved=request.query_params.get("saved"),
            mailed=request.query_params.get("mailed"),
        )

    async def edit_delete(request: Request):
        entry = require_student(request)
        store.forget_token(entry["id"])
        log.event("key_deleted", by="student")
        return page(
            request,
            "message.html",
            title="Key deleted",
            text="Your token is gone from this app. Revoke it in Databricks too, under Settings, Developer, Access tokens. Your personal link and the labs you handed in are kept.",
        )

    async def hand_in_week(request: Request):
        entry, week = require_student(request), request.path_params["week"]
        course = next((w for w in weeks_of(entry) if w["week"] == week), None)
        if not course:
            raise HTTPException(404)
        key, problem = (entry["id"], week), None
        if not course["open"]:
            problem = "The deadline has passed, and you have already handed in this week."
        elif entry["status"] == databricks.DELETED:
            problem = "You deleted your token. Hand in a new one below, then try again."
        elif key in handing_in:
            problem = "We are still copying your labs. Reload this page in a minute."
        else:
            handing_in.add(key)
            try:
                found, files = [], {}
                files, found = await labs.fetch(entry["host"], store.decrypt(entry), course["folder"])
                store.add_handin(entry["id"], week, course["folder"], course["past"], found, files)
            except labs.HandInError as e:
                problem = str(e)
            finally:
                handing_in.discard(key)
        if problem:
            log.event("labs_not_handed_in", week=week, reason=problem)
            return await edit(request, {"week": week, "text": problem})
        log.event("labs_handed_in", week=week, late=course["past"], files=len(files), labs=found)
        return RedirectResponse(f"/me/{request.path_params['secret']}?handed-in={week}#week-{week}", 303)

    async def check_week(request: Request):
        """Start a check of the latest hand-in."""
        entry, week = require_student(request), request.path_params["week"]
        course = next((w for w in weeks_of(entry) if w["week"] == week), None)
        if not course or not course["can_check"]:
            raise HTTPException(404)
        problem = None
        if any(c["status"] == "running" for c in store.checks(entry["id"])):
            problem = "A check is still running. You can start the next one when it is done."
        elif course["checks_left"] < 1:
            problem = f"You have used all {verify.CHECKS_PER_WEEK} checks of this week."
        elif entry["status"] == databricks.DELETED:
            problem = "You deleted your token. Hand in a new one below, then try again."
        if problem:
            log.event("check_refused", week=week, reason=problem)
            return await edit(request, {"week": week, "text": problem})
        check_id = store.add_check(entry["id"], course["handin"]["id"], week)
        log.event("check_asked", check=check_id, week=week, handin=course["handin"]["id"])
        start_check(entry, check_id)
        return RedirectResponse(f"/me/{request.path_params['secret']}/checks/{check_id}", 303)

    async def set_repo(request: Request):
        entry, week = require_student(request), request.path_params["week"]
        if not any(w["week"] == week and w["wants_repo"] for w in weeks_of(entry)):
            raise HTTPException(404)
        repo = github.parse((await _form(request)).get("repo", "")[:300])
        log.event("repo_set", week=week, repo=repo)
        if not repo:
            problem = "Paste the address of your repository. It looks like https://github.com/your-name/databricks_devops."
            return await edit(request, {"week": week, "text": problem})
        store.set_repo(entry["id"], week, repo)
        return RedirectResponse(f"/me/{request.path_params['secret']}#week-{week}", 303)

    def check_page(request: Request, check: dict | None, back: str):
        if not check:
            raise HTTPException(404)
        course = next(c for c in store.courses() if c["week"] == check["week"])
        return page(
            request,
            "check.html",
            check=check,
            course=course,
            report=json.loads(check["report"]) if check["report"] else None,
            student=store.get(check["entry_id"]),
            back=back,
        )

    async def student_check(request: Request):
        entry, check = require_student(request), store.check(request.path_params["check"])
        if check and check["entry_id"] != entry["id"]:
            raise HTTPException(404)
        return check_page(request, check, f"/me/{request.path_params['secret']}")

    # Submissions list: never contains tokens

    async def submissions(request: Request):
        require(request, list_secret)
        done = store.handins()
        entries = [
            {k: e[k] for k in ("email", "host", "status", "updated_at")}
            | {"weeks": sorted(done.get(e["id"], {}))}
            for e in store.all()
        ]
        return page(request, "list.html", entries=entries)

    # Admin

    def admin_page(request: Request, status_code: int = 200, **context):
        return page(
            request,
            "admin.html",
            status_code,
            entries=store.all(),
            base=admin_base(request),
            form_link=f"{public_url}/hand-in/{form_secret}",
            list_link=f"{public_url}/submissions/{list_secret}",
            courses=store.courses(),
            handins=store.handins(),
            checks=store.checks(),
            originals=store.originals(),
            review_ready=review.available(),
            **context,
        )

    async def admin(request: Request):
        require_admin(request)
        return admin_page(request, done=request.query_params.get("done"))

    async def admin_courses(request: Request):
        require_admin(request)
        data = await _form(request)
        try:
            new = [
                (
                    c["week"],
                    data[f"folder-{c['week']}"][:200],
                    datetime.strptime(data[f"deadline-{c['week']}"][:16], "%Y-%m-%dT%H:%M").isoformat(
                        timespec="minutes"
                    ),
                )
                for c in store.courses()
            ]
        except (KeyError, ValueError):
            return admin_page(request, 422, problem="Nothing was saved. Every week needs a deadline.")
        for values in new:
            store.set_course(*values)
        log.event("courses_changed", courses=new)
        return RedirectResponse(f"{admin_base(request)}?done=courses", 303)

    async def admin_update(request: Request):
        require_admin(request)
        entry = require_entry(request)
        data = await _form(request)
        clean, errors = await _validate(data, store.decrypt(entry), strict=False)
        if not errors:
            try:
                store.update(entry["id"], **clean)
                log_change("admin", entry, clean, bool(data.get("token")))
                return RedirectResponse(f"{admin_base(request)}?done=saved", 303)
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

    async def admin_check(request: Request):
        require_admin(request)
        return check_page(request, store.check(request.path_params["check"]), admin_base(request))

    async def admin_originals(request: Request):
        """Take the plain course notebooks from this workspace, to compare hand-ins with."""
        require_admin(request)
        entry, taken, problems = require_entry(request), [], []
        for c in store.courses():
            if not c["folder"]:
                continue
            try:
                files, found = await labs.fetch(entry["host"], store.decrypt(entry), c["folder"])
            except labs.HandInError as e:
                problems.append(f"Week {c['week']}: {e}")
                continue
            store.set_original(c["week"], c["folder"], files)
            taken.append(c["week"])
            log.event("original_saved", week=c["week"], files=len(files), labs=found)
        if problems:
            return admin_page(request, 422, problem=" ".join(problems))
        return RedirectResponse(f"{admin_base(request)}?done=originals", 303)

    async def admin_delete(request: Request):
        require_admin(request)
        store.delete(require_entry(request)["id"])
        log.event("key_deleted", by="admin")
        return RedirectResponse(f"{admin_base(request)}?done=deleted", 303)

    async def admin_delete_all(request: Request):
        require_admin(request)
        if (await _form(request)).get("confirm", "").lower() != "delete all":
            return admin_page(request, 422, problem="Nothing was deleted. Type “delete all” to confirm.")
        count = len(store.all())
        store.delete_all()
        log.event("all_keys_deleted", count=count)
        return RedirectResponse(f"{admin_base(request)}?done=deleted-all", 303)

    def with_token() -> list[dict]:
        return [e for e in store.all() if e["status"] != databricks.DELETED]

    async def admin_recheck(request: Request):
        require_admin(request)
        limit = asyncio.Semaphore(8)

        async def recheck(entry):
            async with limit:
                status = await databricks.check_token(entry["host"], store.decrypt(entry))
                store.set_status(entry, status)
                log.event("key_rechecked", student=entry["email"], before=entry["status"], after=status)

        await asyncio.gather(*(recheck(e) for e in with_token()))
        return RedirectResponse(f"{admin_base(request)}?done=checked", 303)

    async def admin_export(request: Request):
        require_admin(request)
        log.event("tokens_exported", count=len(with_token()))
        text = "\n".join(
            f"[{e['email']}]\nhost  = https://{e['host']}\ntoken = {store.decrypt(e)}\n" for e in with_token()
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

    def admin_routes(path: str) -> list[Route]:
        return [
            Route(path, admin),
            Route(path + "/courses", admin_courses, methods=["POST"]),
            Route(path + "/recheck", admin_recheck, methods=["POST"]),
            Route(path + "/export", admin_export, methods=["POST"]),
            Route(path + "/delete-all", admin_delete_all, methods=["POST"]),
            Route(path + "/checks/{check:int}", admin_check),
            Route(path + "/{id:int}/originals", admin_originals, methods=["POST"]),
            Route(path + "/{id:int}", admin_update, methods=["POST"]),
            Route(path + "/{id:int}/reveal", admin_reveal, methods=["POST"]),
            Route(path + "/{id:int}/new-link", admin_new_link, methods=["POST"]),
            Route(path + "/{id:int}/delete", admin_delete, methods=["POST"]),
        ]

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
            Route("/me/{secret}/hand-in/{week:int}", hand_in_week, methods=["POST"]),
            Route("/me/{secret}/check/{week:int}", check_week, methods=["POST"]),
            Route("/me/{secret}/repo/{week:int}", set_repo, methods=["POST"]),
            Route("/me/{secret}/checks/{check:int}", student_check),
            Route("/submissions/{secret}", submissions),
            *admin_routes("/de2-admin/{secret}"),
            *admin_routes("/admin"),
        ],
        exception_handlers={HTTPException: http_error},
        lifespan=lifespan,
    )
    app.add_middleware(SecurityHeaders)
    app.add_middleware(log.RequestLog)
    app.state.store = store
    return app
