"""Weekly courses: deadlines, and copying a student's course folder when they hand it in."""

import asyncio
import base64
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

import log
import notebooks

VIENNA = ZoneInfo("Europe/Vienna")
# (folder in the student's workspace, deadline in Vienna time). Only the starting values: the admin page changes them.
DEFAULTS = {
    1: ("Get Started with Data Engineering on Databricks", "2027-01-17T23:59"),
    2: ("Data Ingestion with LakeFlow Connect", "2027-01-24T23:59"),
    3: ("Deploy Workloads with Lakeflow Jobs", "2027-01-31T23:59"),
    4: ("Build Data Pipelines with Apache Spark Declarative Pipelines", "2027-02-07T23:59"),
    5: ("DevOps Essentials for Data Engineering", "2027-02-14T23:59"),
}
CONTEXT = ".learn-v2/context.json"
LAB = re.compile(r"(\d+\s+)?((?i:bonus)\s+)?(Lab|LAB)\b")
MAX_FILES, MAX_BYTES = 400, 20_000_000


class HandInError(Exception):
    """Nothing was handed in. The message tells the student what to do."""


def is_open(deadline: str, handed_in: bool, now: datetime | None = None) -> bool:
    """Until the deadline anyone can hand in, any number of times. Later only those who haven't yet."""
    return not handed_in or not is_past(deadline, now)


def is_past(deadline: str, now: datetime | None = None) -> bool:
    end = datetime.fromisoformat(deadline).replace(tzinfo=VIENNA) + timedelta(minutes=1)  # 23:59 is included
    return (now or datetime.now(UTC)) >= end


def unsolved_cells(source: str, language: str) -> int:
    """Count code cells that still have a <FILL_IN> placeholder."""
    return sum(notebooks.is_blank(cell) for cell in notebooks.cells(source, language))


def _client(host: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=f"https://{host}/api/2.0/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=8),
    )


async def fetch(host: str, token: str, folder: str) -> tuple[dict[str, str], list[dict]]:
    """Return (files by path as base64, one {name, unsolved} per lab) of a course folder."""
    async with _client(host, token) as client:
        try:
            return await _fetch(client, folder)
        except httpx.HTTPError as e:
            log.event("course_fetch_failed", error=repr(e))
            raise HandInError("Databricks didn't answer. Try again in a few minutes.") from e


async def _get(client: httpx.AsyncClient, call: str, **params) -> dict:
    r = await client.get(call, params=params)
    if r.status_code == 200:
        return r.json()
    log.event("course_fetch_failed", call=call, http_status=r.status_code, answer=r.text[:300])
    if r.status_code in (401, 403):
        raise HandInError("Databricks didn't accept your token. Hand in a new one below, then try again.")
    raise HandInError("Databricks couldn't give us your notebooks. Try again in a few minutes.")


async def _list(client: httpx.AsyncClient, path: str) -> list[dict]:
    objects = (await _get(client, "workspace/list", path=path)).get("objects", [])
    return [o | {"name": o["path"].rsplit("/", 1)[1]} for o in objects]


async def _find(client: httpx.AsyncClient, home: str, folder: str) -> str | None:
    level = [home]
    for _ in range(3):
        found = [await _list(client, p) for p in level]
        dirs = [
            o
            for objects in found
            for o in objects
            if o["object_type"] in ("DIRECTORY", "REPO") and not o["name"].startswith(".")
        ]
        for o in dirs:
            if o["name"].strip().lower() == folder.strip().lower():
                return o["path"]
        level = [o["path"] for o in dirs][:30]
    return None


async def _home(client: httpx.AsyncClient, folder: str) -> tuple[str, str | None]:
    """Return the student's home folder and the course in it. Asking who they are would need another scope."""
    homes = [
        o["path"]
        for o in await _list(client, "/Users")
        if o["object_type"] == "DIRECTORY" and "@" in o["name"]
    ]
    found = [(home, await _find(client, home, folder)) for home in homes[:20]]
    if len(found) > 1:  # a workspace shared with others
        found = [(home, root) for home, root in found if root] or found[:1]
    if len(found) > 1:
        log.event("several_homes", count=len(found))
        raise HandInError(
            "More than one person has this course in your workspace, so we can't tell which one is yours. Use your own workspace, or ask Zoltan."
        )
    if not found:
        raise HandInError("We can't find your home folder in your workspace. Ask Zoltan to look at it.")
    return found[0]


async def home(host: str, token: str, folder: str) -> str:
    async with _client(host, token) as client:
        return (await _home(client, folder))[0]


async def _fetch(client: httpx.AsyncClient, folder: str) -> tuple[dict[str, str], list[dict]]:
    home, root = await _home(client, folder)
    if not root:
        raise HandInError(
            f"There is no folder called “{folder}” in your workspace's home folder. Import the course, or give the folder its original name back."
        )
    # The setup of some courses looks for this file in the course folder and every folder above it.
    context, parent = None, root
    while parent.startswith(home) and not context:
        r = await client.get("workspace/export", params={"path": f"{parent}/{CONTEXT}", "format": "AUTO"})
        context = r.json().get("content") if r.status_code == 200 else None
        parent = parent.rsplit("/", 1)[0]
    items, queue = [], [root]
    while queue:
        for o in await _list(client, queue.pop()):
            if o["object_type"] == "DIRECTORY" and o["name"] != "images":
                queue.append(o["path"])
            elif o["object_type"] in ("NOTEBOOK", "FILE"):
                items.append(o)
        if len(items) > MAX_FILES:
            raise HandInError("Your course folder has too many files. Move your own files out of it.")

    async def export(o):
        kind = "SOURCE" if o["object_type"] == "NOTEBOOK" else "AUTO"
        return (await _get(client, "workspace/export", path=o["path"], format=kind)).get("content", "")

    contents = []
    for i in range(0, len(items), 8):
        contents += await asyncio.gather(*(export(o) for o in items[i : i + 8]))
        if sum(map(len, contents)) > MAX_BYTES:
            raise HandInError("Your course folder is too big. Move your own files out of it.")

    files, found = {CONTEXT: context} if context else {}, []
    for o, content in zip(items, contents, strict=True):
        language = f".{o['language'].lower()}" if o["object_type"] == "NOTEBOOK" else ""
        files[o["path"].removeprefix(root + "/") + language] = content
        if o["object_type"] == "NOTEBOOK" and LAB.match(o["name"]):
            source = base64.b64decode(content).decode(errors="replace")
            found.append({"name": o["name"], "unsolved": unsolved_cells(source, o["language"].lower())})
    if not found:
        raise HandInError(f"There are no labs in your “{folder}” folder. Import the course again.")
    return files, sorted(found, key=lambda lab: lab["name"])
