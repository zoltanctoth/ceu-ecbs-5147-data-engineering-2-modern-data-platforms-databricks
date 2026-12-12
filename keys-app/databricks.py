"""Workspace address parsing and the read-only check that a token works."""

import re
from urllib.parse import urlsplit

import httpx

# Only real workspace addresses, so the form can't make the server call anything else.
WORKSPACE = re.compile(
    r"(?!(?:accounts|login|docs|www)\.)[a-z0-9-]+\.cloud\.databricks\.com"
    r"|adb-\d+\.\d+\.azuredatabricks\.net"
    r"|\d+\.\d+\.gcp\.databricks\.com"
)

WORKING, LIMITED, UNCHECKED, REJECTED, NO_WORKSPACE = (
    "working",
    "limited",
    "unchecked",
    "rejected",
    "no-workspace",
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
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            r = await client.get(
                f"https://{host}/api/2.0/preview/scim/v2/Me", headers={"Authorization": f"Bearer {token}"}
            )
    except httpx.ConnectError:
        return NO_WORKSPACE
    except httpx.HTTPError:
        return UNCHECKED
    if r.status_code == 200:
        return WORKING
    if r.status_code == 401 or (r.status_code == 403 and "invalid access token" in r.text.lower()):
        return REJECTED
    if r.status_code == 403:
        return LIMITED  # a valid token whose scopes don't cover this call
    return UNCHECKED
