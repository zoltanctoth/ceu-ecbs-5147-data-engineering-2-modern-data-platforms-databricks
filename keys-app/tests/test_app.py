import json
import re

import pytest
from cryptography.fernet import Fernet
from starlette.testclient import TestClient

import databricks
import mail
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
    assert store.all() == [] and public.get(path).status_code == 404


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
