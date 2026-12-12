import asyncio
import base64
import json
import re
from datetime import datetime

import httpx
import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

import databricks
import labs
import mail
import review
import verify
from app import create_app

FORM, LIST, ADMIN = "form" * 8, "list" * 8, "admin" * 8
TOKEN, TOKEN2 = "dapi" + "a" * 32, "dapi" + "b" * 32
HOST = "dbc-1234abcd-5678.cloud.databricks.com"
ENTRY = {"email": "Anna@student.ceu.edu", "host": f"https://{HOST}/browse?o=1", "token": TOKEN}


@pytest.fixture
def status(monkeypatch):
    result = {"value": databricks.WORKING}

    async def fake_check(host, token):
        return result["value"]

    monkeypatch.setattr(databricks, "check_token", fake_check)
    return result


@pytest.fixture
def app(monkeypatch, tmp_path, status):
    env = {
        "DE2_FORM_SECRET": FORM,
        "DE2_LIST_SECRET": LIST,
        "DE2_ADMIN_SECRET": ADMIN,
        "DE2_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "DE2_PUBLIC_URL": "https://public.test",
        "DE2_ADMIN_HOST": "admin.test",
        "DE2_ADMIN_USER": "teacher",
        "DE2_ADMIN_PASSWORD": "chalk",
        "DE2_DATA_DIR": str(tmp_path),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return create_app()


@pytest.fixture
def public(app):
    return TestClient(app, base_url="https://public.test")


@pytest.fixture
def admin(app):
    return TestClient(app, base_url="https://admin.test")


def hand_in(client, **changes):
    r = client.post(f"/hand-in/{FORM}", data=ENTRY | changes, follow_redirects=False)
    return r


def edit_path(response):
    return response.headers["location"].split("?")[0]


def test_wrong_secrets_are_404(public, admin):
    for path in ("/hand-in/x", "/submissions/x", "/me/x", f"/submissions/{FORM}", f"/hand-in/{LIST}"):
        assert public.get(path).status_code == 404
    assert admin.get("/de2-admin/x").status_code == 404
    assert admin.get(f"/de2-admin/{LIST}").status_code == 404


def test_admin_is_not_served_on_the_public_host(public, admin):
    hand_in(public)
    assert public.get(f"/de2-admin/{ADMIN}").status_code == 404
    for action in ("recheck", "export", "delete-all", "1", "1/reveal", "1/new-link", "1/delete"):
        assert public.post(f"/de2-admin/{ADMIN}/{action}", data={"confirm": "delete all"}).status_code == 404
    assert "anna@student.ceu.edu" in admin.get(f"/de2-admin/{ADMIN}").text


def test_hand_in_then_list(app, public):
    r = hand_in(public)
    assert r.status_code == 303
    page = public.get(r.headers["location"])
    assert "handed in" in page.text and TOKEN not in page.text
    link = f"https://public.test{edit_path(r)}"
    assert f'value="{link}"' in page.text and "last time" in page.text
    later = public.get(edit_path(r)).text
    assert f'value="{link}"' not in later and 'name="host"' in later and 'name="token"' in later
    listing = public.get(f"/submissions/{LIST}").text
    assert "anna<wbr>@student.ceu.edu" in listing and "Works" in listing and TOKEN not in listing


@pytest.fixture
def smtp(monkeypatch):
    for k, v in {
        "DE2_SMTP_HOST": "smtp.test",
        "DE2_MAIL_FROM": "noreply@x.test",
        "DE2_MAIL_REPLY_TO": "z@y.test",
    }.items():
        monkeypatch.setenv(k, v)
    sent = []
    monkeypatch.setattr(mail, "_send", lambda m: sent.append(m) or "Ok")
    return sent


def test_link_is_mailed_without_the_token(public, smtp):
    r = hand_in(public)
    body = smtp[0].get_content()
    assert smtp[0]["To"] == "anna@student.ceu.edu" and smtp[0]["Reply-To"] == "z@y.test"
    assert (
        f"https://public.test{edit_path(r)}\n" in body and f"https://{HOST}\n" in body and TOKEN not in body
    )
    assert "We also sent it" in public.get(r.headers["location"]).text


def test_mail_failure_does_not_lose_the_key(app, public, smtp, monkeypatch, tmp_path):
    monkeypatch.setattr(mail, "_send", lambda m: 1 / 0)
    r = hand_in(public)
    assert r.status_code == 303 and len(app.state.store.all()) == 1
    assert "We also sent it" not in public.get(r.headers["location"]).text
    assert "mail_failed" in read_log(tmp_path)


def test_rejected_key_sends_no_mail(public, smtp, status):
    status["value"] = databricks.REJECTED
    hand_in(public)
    assert smtp == []


def read_log(tmp_path):
    return (tmp_path / "logs" / "app.log").read_text()


def test_log_tells_the_story_without_secrets(app, public, admin, status, tmp_path):
    path = edit_path(hand_in(public))
    public.get(path)
    public.post(path, data={"host": HOST, "token": TOKEN2})
    public.post(path, data={"host": TOKEN, "token": "x" + TOKEN2})
    hand_in(public, email=TOKEN, host=f"https://{TOKEN}.example.com")
    hand_in(public)
    public.get(f"{path}x")
    public.get(f"/hand-ins/{FORM}")
    public.post("/client-log", data={"what": "script_error", "detail": f"at {path} {TOKEN}"})
    base = f"/de2-admin/{ADMIN}"
    for action in ("1/reveal", "1/new-link", "recheck", "export", "1/delete"):
        admin.post(f"{base}/{action}")
    text = read_log(tmp_path)
    for secret in (TOKEN, TOKEN2, FORM, LIST, ADMIN, path.split("/")[-1]):
        assert secret not in text
    events = [json.loads(line) for line in text.splitlines()]
    assert {e["event"] for e in events} >= {
        "started", "request", "form_received", "form_checked", "key_added", "key_changed", "key_deleted",
        "email_already_used", "unknown_personal_link", "token_shown", "personal_link_replaced",
        "key_rechecked", "tokens_exported", "browser",
    }  # fmt: skip
    changed = next(e for e in events if e["event"] == "key_changed")
    assert changed["student"] == "anna@student.ceu.edu" and changed["new_token"] is True
    assert any(e["event"] == "request" and e["request"] == changed["request"] for e in events)


def test_crash_is_logged(app, tmp_path, monkeypatch):
    monkeypatch.setattr(app.state.store, "all", lambda: 1 / 0)
    client = TestClient(app, base_url="https://public.test", raise_server_exceptions=False)
    assert client.get(f"/submissions/{LIST}").status_code == 500
    text = read_log(tmp_path)
    assert '"event": "crash"' in text and "ZeroDivisionError" in text and LIST not in text


def test_nothing_readable_on_disk(app, public, tmp_path):
    edit_token = edit_path(hand_in(public)).split("/")[-1]
    raw = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert TOKEN.encode() not in raw and edit_token.encode() not in raw


def test_second_hand_in_cannot_overwrite(app, public):
    hand_in(public)
    r = hand_in(public, token=TOKEN2)
    assert r.status_code == 422 and "already handed in" in r.text
    assert app.state.store.decrypt(app.state.store.all()[0]) == TOKEN


@pytest.mark.parametrize("bad", [databricks.REJECTED, databricks.NO_WORKSPACE])
def test_bad_keys_are_not_stored_and_not_echoed(app, public, status, bad):
    status["value"] = bad
    r = hand_in(public)
    assert r.status_code == 422 and TOKEN not in r.text
    assert app.state.store.all() == []


def test_student_updates_and_deletes(app, public):
    path = edit_path(hand_in(public))
    store = app.state.store
    public.post(path, data={"host": HOST, "token": ""})
    assert store.decrypt(store.all()[0]) == TOKEN
    public.post(path, data={"host": HOST, "token": TOKEN2, "email": "other@ceu.edu"})
    assert store.decrypt(store.all()[0]) == TOKEN2
    assert store.all()[0]["email"] == "anna@student.ceu.edu"
    assert public.post(f"{path}/delete").status_code == 200
    kept = store.all()[0]
    assert store.decrypt(kept) == "" and kept["status"] == databricks.DELETED
    assert "You deleted your token" in public.get(path).text
    public.post(path, data={"host": HOST, "token": TOKEN})
    assert store.decrypt(store.all()[0]) == TOKEN


def test_admin_actions(app, public, admin, status):
    old_path = edit_path(hand_in(public))
    base, store = f"/de2-admin/{ADMIN}", app.state.store
    assert TOKEN not in admin.get(base).text
    assert admin.post(f"{base}/1/reveal").json() == {"token": TOKEN}
    assert f"host  = https://{HOST}\ntoken = {TOKEN}" in admin.post(f"{base}/export").text

    r = admin.post(f"{base}/1/new-link")
    new_path = re.search(r"https://public\.test(/me/[\w-]+)", r.text)[1]
    assert public.get(old_path).status_code == 404 and public.get(new_path).status_code == 200

    admin.post(f"{base}/1", data={"email": "anna2@ceu.edu", "host": HOST, "token": TOKEN2})
    assert store.all()[0]["email"] == "anna2@ceu.edu" and store.decrypt(store.all()[0]) == TOKEN2

    hand_in(public)
    r = admin.post(f"{base}/1", data={"email": ENTRY["email"], "host": HOST, "token": ""})
    assert r.status_code == 422 and "already uses this email" in r.text

    status["value"] = databricks.REJECTED
    admin.post(f"{base}/recheck")
    assert {e["status"] for e in store.all()} == {databricks.REJECTED}

    admin.post(f"{base}/1/delete")
    assert len(store.all()) == 1
    admin.post(f"{base}/delete-all", data={"confirm": "no"})
    assert len(store.all()) == 1
    admin.post(f"{base}/delete-all", data={"confirm": "delete all"})
    assert store.all() == []


def test_headers(public):
    h = public.get(f"/hand-in/{FORM}").headers
    assert h["referrer-policy"] == "no-referrer" and h["cache-control"] == "no-store"
    assert "noindex" in h["x-robots-tag"]


@pytest.mark.parametrize(
    "value, host",
    [
        (f"https://{HOST}/?o=123#job", HOST),
        (f"https://{HOST}/settings/user/developer/access-tokens?o=7474650000000000", HOST),
        (f"  {HOST.upper()} ", HOST),
        ("adb-123.4.azuredatabricks.net", "adb-123.4.azuredatabricks.net"),
        ("https://accounts.cloud.databricks.com", None),
        ("https://evil.com/.cloud.databricks.com", None),
        (f"https://{HOST}.evil.com", None),
        (f"https://{HOST}@evil.com", None),
        ("http://localhost:8000", None),
        ("https://[", None),
        ("", None),
    ],
)
def test_parse_host(value, host):
    assert databricks.parse_host(value) == host


def test_short_secret_stops_startup(app, monkeypatch):
    monkeypatch.setenv("DE2_ADMIN_SECRET", "short")
    with pytest.raises(RuntimeError):
        create_app()


HOME = "/Users/anna+x@ceu.edu"
COURSE = labs.DEFAULTS[1][0]
SOLVED = "# Databricks notebook source\n# MAGIC %md\n# MAGIC Replace `<FILL_IN>`\n\n# COMMAND ----------\n\n# MAGIC %sql\n# MAGIC SELECT 1"
BLANK = (
    SOLVED
    + "\n\n# COMMAND ----------\n\n# MAGIC %sql\n# MAGIC <FILL_IN>\n\n# COMMAND ----------\n\n<FILL-IN>"
)


@pytest.fixture
def workspace(monkeypatch):
    """A fake workspace: {path: source}. Folders follow from the paths."""
    files = {
        f"{HOME}/school/{COURSE}/03 Lab - Tables": BLANK,
        f"{HOME}/school/{COURSE}/17 Lab (Bonus) - More": SOLVED,
        f"{HOME}/school/{COURSE}/02 Demo - The Lab Environment": BLANK,
        f"{HOME}/school/{COURSE}/Includes/data/a.csv": "x,y",
        f"{HOME}/school/{COURSE}/Includes/images/a.png": "png",
    }
    state = {"files": files, "status": 200}

    def handler(request):
        assert request.url.host == HOST and request.headers["authorization"] == f"Bearer {TOKEN}"
        if state["status"] != 200:
            return httpx.Response(state["status"], json={"message": "no"})
        call, path = request.url.path.removeprefix("/api/2.0/"), request.url.params.get("path")
        if call == "workspace/export" and path not in files:
            return httpx.Response(404, json={"message": "no such file"})
        if call == "workspace/export":
            return httpx.Response(200, json={"content": base64.b64encode(files[path].encode()).decode()})
        children = {}
        for f in files:
            if f.startswith(path + "/"):
                name, _, rest = f.removeprefix(path + "/").partition("/")
                kind = "DIRECTORY" if rest else "FILE" if "." in name else "NOTEBOOK"
                children[name] = {"path": f"{path}/{name}", "object_type": kind, "language": "PYTHON"}
        return httpx.Response(200, json={"objects": list(children.values())} if children else {})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        labs.httpx, "AsyncClient", lambda **kw: real(**kw | {"transport": httpx.MockTransport(handler)})
    )
    return state


def set_deadline(app, deadline, week=1):
    app.state.store.set_course(week, COURSE, deadline)


def test_hand_in_labs(app, public, admin, workspace):
    path = edit_path(hand_in(public))
    set_deadline(app, "2099-01-01T23:59")
    app.state.store.set_course(3, "", "2099-01-01T23:59")
    page = public.get(path).text
    assert "Week 1" in page and "Week 2" in page and "Week 3" not in page  # week 3 has no course yet
    page = public.post(f"{path}/hand-in/1").text
    assert "1 of 2 labs still has placeholders" in page and "03 Lab - Tables: 2 cells to solve" in page
    assert (
        "Hand in again" in page and "late" not in page.split('id="week-1"')[1].split("</li>\n      <li id")[0]
    )

    workspace["files"][f"{HOME}/school/{COURSE}/03 Lab - Tables"] = SOLVED
    assert "We copied 2 labs, with no placeholders left" in public.post(f"{path}/hand-in/1").text
    stored = app.state.store.handins(1)[1][1]
    files = app.state.store.handin_files(stored["id"])
    assert set(files) == {
        "03 Lab - Tables.python", "17 Lab (Bonus) - More.python",
        "02 Demo - The Lab Environment.python", "Includes/data/a.csv",
    }  # fmt: skip
    assert base64.b64decode(files["03 Lab - Tables.python"]).decode() == SOLVED
    assert "Week 1, " in admin.get(f"/de2-admin/{ADMIN}").text
    assert "Labs of week 1" in public.get(f"/submissions/{LIST}").text
    public.post(f"{path}/delete")
    assert app.state.store.handins(1)
    admin.post(f"/de2-admin/{ADMIN}/1/delete")
    assert app.state.store.handins() == {}


def test_after_the_deadline_only_the_first_hand_in(app, public, workspace):
    path = edit_path(hand_in(public))
    set_deadline(app, "2020-01-01T23:59")
    app.state.store.set_course(3, "", "2099-01-01T23:59")
    assert ", late" in public.post(f"{path}/hand-in/1").text
    r = public.post(f"{path}/hand-in/1")
    assert r.status_code == 422 and "deadline has passed" in r.text and "Hand in again" not in r.text
    assert public.post(f"{path}/hand-in/3").status_code == 404


def test_failed_hand_in_stores_nothing(app, public, workspace):
    path = edit_path(hand_in(public))
    workspace["status"] = 403
    assert "accept your token" in public.post(f"{path}/hand-in/1").text
    workspace["status"] = 500
    assert "Try again" in public.post(f"{path}/hand-in/1").text
    workspace["status"] = 200
    workspace["files"].clear()
    workspace["files"][f"{HOME}/notes"] = SOLVED
    assert "There is no folder called" in public.post(f"{path}/hand-in/1").text
    assert app.state.store.handins() == {}


def test_deadline_minute_is_included():
    def at(text):
        return datetime.fromisoformat(text).replace(tzinfo=labs.VIENNA)

    assert not labs.is_past("2027-01-17T23:59", at("2027-01-17T23:59:59"))
    assert labs.is_past("2027-01-17T23:59", at("2027-01-18T00:00:00"))


def test_admin_changes_weeks(app, admin, public, workspace):
    path = edit_path(hand_in(public))
    url = f"/de2-admin/{ADMIN}/courses"
    data = {f"folder-{w}": f"Course {w}" for w in range(1, 6)} | {
        f"deadline-{w}": f"2027-03-0{w}T12:00" for w in range(1, 6)
    }
    assert "Weeks saved" in admin.post(url, data=data).text
    page = public.get(path).text
    assert "Course 3" in page and "Due Wednesday 3 March, 12:00" in page
    assert admin.post(url, data=data | {"deadline-5": ""}).status_code == 422
    assert app.state.store.courses()[4]["deadline"] == "2027-03-05T12:00"
    assert public.post(url, data=data).status_code == 404


def test_token_without_permissions_is_refused(app, public, status):
    status["value"] = databricks.LIMITED
    r = hand_in(public)
    assert r.status_code == 422 and "workspace and jobs" in r.text and app.state.store.all() == []


def test_verify_a_week(app, public, admin, workspace, monkeypatch):
    path = edit_path(hand_in(public))
    other = edit_path(hand_in(public, email="ben@ceu.edu"))
    public.post(f"{path}/hand-in/1")
    page = public.get(path).text
    assert "Verify my labs" not in page and public.post(f"{path}/check/1").status_code == 404
    assert "Week 2: There is no folder" in admin.post(f"/de2-admin/{ADMIN}/1/originals").text
    assert app.state.store.originals().keys() == {1}
    assert "Verify my labs" not in public.get(path).text  # no API key yet
    monkeypatch.setenv("DE2_ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("DE2_REVIEW_MODEL", "a-model")

    outcome = {"status": "failed", "stage": "Databricks didn't answer."}
    report = {
        "labs": [
            {
                "name": "03 Lab - Tables", "problem": "", "own_tables": False, "reviewed": True, "later": "Fine.",
                "tampering": False, "steps": [], "others": [{"cell": 2, "setup": True, "code": "c", "error": "boom"}],
                "tasks": [{"cell": 3, "task": "Make it", "solution": "wrong", "comment": "weak",
                           "why": "Because <b>x</b>", "run": "failed", "error": "[OOPS]"}],
            }
        ],
        "problem": "",
        "totals": {"tasks": 1, "solved": 0, "wrong": 1, "not_solved": 0, "need_comment": 1, "good_comments": 0,
                   "failed": 2},
    }  # fmt: skip

    async def fake_check(store, entry, check_id):
        store.update_check(check_id, **outcome)

    monkeypatch.setattr(verify, "check", fake_check)
    assert review.available()
    assert "3 checks left" in public.get(path).text
    assert "This try doesn't count" in public.post(f"{path}/check/1").text
    assert "3 checks left" in public.get(path).text

    outcome.update(status="done", stage="Done", report=json.dumps(report))
    for left in ("2 checks left", "1 check left", "Read the report"):
        r = public.post(f"{path}/check/1", follow_redirects=False)
        assert r.status_code == 303 and left in public.get(path).text
    shown = public.get(r.headers["location"]).text
    for text in (
        "0 of 1",
        "Not right yet",
        "Comment needs more",
        "[OOPS]",
        "Because &lt;b&gt;x",
        "The setup failed",
    ):
        assert text in shown
    assert "used all 3 checks" in public.post(f"{path}/check/1").text
    check_id = r.headers["location"].rsplit("/", 1)[1]
    assert public.get(f"{other}/checks/{check_id}").status_code == 404
    assert public.get(f"/de2-admin/{ADMIN}/checks/{check_id}").status_code == 404
    assert "[OOPS]" in admin.get(f"/de2-admin/{ADMIN}/checks/{check_id}").text
    assert "0 of 1 solved" in admin.get(f"/de2-admin/{ADMIN}").text
    admin.post(f"/de2-admin/{ADMIN}/1/delete")
    assert app.state.store.checks() == []


def test_restart_during_a_check(app, public, workspace, monkeypatch):
    path = edit_path(hand_in(public))
    public.post(f"{path}/hand-in/1")
    store, resumed = app.state.store, []
    waiting, running = store.add_check(1, 1, 1), store.add_check(1, 1, 1)
    store.update_check(running, run_id=7, folder="/Users/a/x")

    async def fake_check(store, entry, check_id):
        resumed.append(check_id)

    monkeypatch.setattr(verify, "check", fake_check)
    with TestClient(app, base_url="https://public.test"):
        pass
    assert resumed == [running] and store.check(waiting)["status"] == "failed"


def test_github_link_for_the_git_lab(app, public, workspace):
    path = edit_path(hand_in(public))
    public.post(f"{path}/hand-in/1")
    assert "GitHub repository" not in public.get(path).text
    assert public.post(f"{path}/repo/1", data={"repo": "https://github.com/a/b"}).status_code == 404
    workspace["files"][f"{HOME}/school/{COURSE}/13 Lab - Git Folders and GitHub"] = SOLVED
    public.post(f"{path}/hand-in/1")
    assert "Paste the address" in public.post(f"{path}/repo/1", data={"repo": "nope"}).text
    assert (
        'value="https://github.com/a/b"'
        in public.post(f"{path}/repo/1", data={"repo": "github.com/a/b.git"}).text
    )


def test_shared_workspace(app, public, workspace):
    path = edit_path(hand_in(public))
    workspace["files"]["/Users/ben@ceu.edu/notes"] = SOLVED
    public.post(f"{path}/hand-in/1")
    assert len(app.state.store.handins(1)[1]) == 1
    workspace["files"][f"/Users/ben@ceu.edu/{COURSE}/03 Lab - Tables"] = SOLVED
    assert "which one is yours" in public.post(f"{path}/hand-in/1").text


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ([(200, "{}"), (200, "{}")], "working"),
        ([(200, "{}"), (403, "required scopes: jobs")], "limited"),
        ([(403, "required scopes: workspace"), (200, "{}")], "limited"),
        ([(403, "Invalid access token")], "rejected"),
        ([(401, "")], "rejected"),
        ([(503, "")], "unchecked"),
    ],
)
def test_token_check(monkeypatch, answers, expected):
    left, real = list(answers), httpx.AsyncClient

    def handler(request):
        assert request.url.path.startswith("/api/2.")
        code, text = left.pop(0)
        return httpx.Response(code, text=text)

    monkeypatch.setattr(
        databricks.httpx, "AsyncClient", lambda **kw: real(**kw | {"transport": httpx.MockTransport(handler)})
    )
    assert asyncio.run(databricks._check_token(HOST, TOKEN))[0] == expected


def test_admin_with_a_password(public, admin):
    hand_in(public)
    assert public.get("/admin", auth=("teacher", "chalk")).status_code == 404  # only on the admin's host
    r = admin.get("/admin")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert admin.get("/admin", auth=("teacher", "wrong")).status_code == 401
    assert admin.get("/admin", headers={"Authorization": "Basic %%%"}).status_code == 401
    admin.auth = ("teacher", "chalk")
    page = admin.get("/admin").text
    assert "anna@student.ceu.edu" in page and 'action="/admin/1/delete"' in page and ADMIN not in page
    assert f"https://public.test/hand-in/{FORM}" in page and f"https://public.test/submissions/{LIST}" in page
    # Another website can make the browser post here with the saved password.
    for headers in ({}, {"Sec-Fetch-Site": "cross-site"}):
        assert admin.post("/admin/1/delete", headers=headers).status_code == 403
    ours = {"Sec-Fetch-Site": "same-origin"}
    assert admin.post("/admin/1/reveal", headers=ours).json() == {"token": TOKEN}
    r = admin.post("/admin/1/delete", headers=ours, follow_redirects=False)
    assert r.headers["location"] == "/admin?done=deleted"


def test_every_admin_route_needs_the_password(app, admin):
    paths = [r.path for r in app.routes if r.path.startswith("/admin")]
    assert len(paths) == 11
    for route in app.routes:
        if route.path.startswith("/admin"):
            path = route.path.replace("{id:int}", "1").replace("{check:int}", "1")
            method = "POST" if "POST" in route.methods else "GET"
            assert admin.request(method, path, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 401


def test_password_guessing_is_stopped(admin):
    for _ in range(10):
        assert admin.get("/admin", auth=("teacher", "guess")).status_code == 401
    assert admin.get("/admin", auth=("teacher", "chalk")).status_code == 429
    other = {"X-Forwarded-For": "10.0.0.9"}
    assert admin.get("/admin", auth=("teacher", "chalk"), headers=other).status_code == 200


def test_no_password_set_means_no_admin_page(app, monkeypatch):
    monkeypatch.setenv("DE2_ADMIN_PASSWORD", "")
    admin = TestClient(create_app(), base_url="https://admin.test")
    assert admin.get("/admin", auth=("teacher", "")).status_code == 404
    assert admin.get(f"/de2-admin/{ADMIN}").status_code == 200
