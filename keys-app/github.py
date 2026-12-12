"""Checks the repository a student made in the Git lab. Only public information, no token."""

import re

import httpx

import log

REPO = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9-]{1,39})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?(?:[/?#].*)?"
)


def parse(link: str) -> str | None:
    """Return owner/name, or None if this is not a link to a repository."""
    found = REPO.fullmatch(link.strip())
    return f"{found[1]}/{found[2]}" if found and found[2] not in (".", "..") else None


async def steps(repo: str) -> tuple[list[dict], str]:
    """Return (what we found of the lab's steps, a problem or an empty string)."""
    try:
        async with httpx.AsyncClient(
            base_url=f"https://api.github.com/repos/{repo}", timeout=20, follow_redirects=True
        ) as client:
            about = await client.get("")
            if about.status_code == 404:
                return [], "We can't see your repository. Check the link, and make the repository public."
            about.raise_for_status()
            pulls = await client.get("/pulls", params={"state": "all", "per_page": 50})
            pulls.raise_for_status()
            files = await client.get("/contents", params={"ref": about.json()["default_branch"]})
            if files.status_code != 404:  # 404 means that the repository is empty
                files.raise_for_status()
            names = {f["name"].lower() for f in files.json()} if files.status_code == 200 else set()
            found = pulls.json()
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        log.event("github_check_failed", repo=repo, error=repr(e))
        return [], "GitHub didn't answer, so your repository was not checked. Verify again later."
    merged = any(p.get("merged_at") for p in found)
    return [
        {"text": "README.md is pushed to your main branch", "done": "readme.md" in names},
        {"text": "You opened a pull request", "done": bool(found)},
        {"text": "The pull request is merged", "done": merged},
        {
            "text": "The new_feature notebook is in your main branch",
            "done": any(n.startswith("new_feature") for n in names),
        },
    ], ""
