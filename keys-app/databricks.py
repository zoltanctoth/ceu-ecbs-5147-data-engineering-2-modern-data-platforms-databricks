"""Workspace address parsing and the read-only check that a token works."""

import re
import time
from urllib.parse import urlsplit

import httpx

import log

# Only real workspace addresses, so the form can't make the server call anything else.
WORKSPACE = re.compile(
    r"(?!(?:accounts|login|docs|www)\.)[a-z0-9-]+\.cloud\.databricks\.com"
    r"|adb-\d+\.\d+\.azuredatabricks\.net"
    r"|\d+\.\d+\.gcp\.databricks\.com"
)

WORKING, LIMITED, UNCHECKED, REJECTED, NO_WORKSPACE, DELETED = (
    "working",
    "limited",
    "unchecked",
    "rejected",
    "no-workspace",
    "deleted",
)


def parse_host(value: str) -> str | None:
    """Take whatever was copied from the address bar and return the workspace hostname."""
    value = value.strip()
    try:
        host = urlsplit(value if "://" in value else f"https://{value}").hostname or ""
    except ValueError:
        return None
    return host if WORKSPACE.fullmatch(host) else None


async def check_token(host: str, token: str) -> str:
    started = time.perf_counter()
    status, details = await _check_token(host, token)
    ms = round((time.perf_counter() - started) * 1000)
    log.event("databricks_check", workspace=host, result=status, ms=ms, **details)
    return status


async def _check_token(host: str, token: str) -> tuple[str, dict]:
    """Copying the labs needs the scope workspace, running them needs jobs."""
    headers = {"Authorization": f"Bearer {token}"}
    missing = []
    try:
        async with httpx.AsyncClient(
            base_url=f"https://{host}/api/", headers=headers, timeout=10, follow_redirects=False
        ) as client:
            for scope, path in (
                ("workspace", "2.0/workspace/get-status?path=/"),
                ("jobs", "2.2/jobs/list?limit=1"),
            ):
                r = await client.get(path)
                answer = r.text.lower()
                # Only for failures: a success could put the student's data in the log.
                details = {"http_status": r.status_code, "answer": r.text[:500].replace(token, "[token]")}
                if r.status_code == 401 or (r.status_code == 403 and "invalid access token" in answer):
                    return REJECTED, details
                if r.status_code == 403:  # a valid token whose scopes don't cover this call
                    missing.append(scope)
                elif r.status_code != 200:
                    return UNCHECKED, details
    except httpx.ConnectError as e:
        return NO_WORKSPACE, {"error": repr(e)}
    except httpx.HTTPError as e:
        return UNCHECKED, {"error": repr(e)}
    return (LIMITED if missing else WORKING), {"missing_scopes": missing}
