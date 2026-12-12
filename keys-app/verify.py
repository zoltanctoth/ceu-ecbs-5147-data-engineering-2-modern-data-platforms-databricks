"""Checks a handed-in week: runs a copy in the student's workspace, then has every lab reviewed."""

import asyncio
import base64
import json
import re
import traceback
from pathlib import Path, PurePosixPath

import httpx

import built
import github
import labs
import log
import notebooks
import review

CHECKS_PER_WEEK = 3
RUN_SECONDS = 30 * 60
DRIVER = Path(__file__).with_name("driver.py")
CREATES = re.compile(
    r"\bCREATE\s+(?:OR\s+(?:REPLACE|REFRESH)\s+)?(?:(?:STREAMING|MATERIALIZED|TEMP|TEMPORARY)\s+)*(?:TABLE|VIEW)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?`?([a-z_0-9.]+)",
    re.IGNORECASE,
)
READS = re.compile(r"\b(?:FROM|JOIN|TABLE|HISTORY)\s+`?([a-z_0-9.]+)", re.IGNORECASE)
PREFIX = re.compile(r"def build_user_catalog\(\s*prefix[^=]*=\s*[\"'](\w+)[\"']")
FORCED = re.compile(r"catalog_forced\s*=\s*None")


class CheckError(Exception):
    """The check did not finish. The message tells the student what to do."""


# Preparing the run


def text(content: str) -> str:
    return base64.b64decode(content).decode(errors="replace").replace("\r\n", "\n")


def split(files: dict[str, str]) -> tuple[dict[str, dict], dict[str, str]]:
    """Separate {path without extension: notebook} from the plain files."""
    found, plain = {}, {}
    for path, content in files.items():
        base, _, language = path.rpartition(".")
        source = text(content) if language in ("python", "sql") else ""
        if notebooks.NOTEBOOK.match(source):
            found[base] = {"language": language, "source": source}
        else:
            plain[path] = content
    return found, plain


def _setup(all_notebooks: dict, lab_path: str, target: str, seen: tuple = ()) -> list[dict]:
    """The cells of a notebook that a lab starts with %run, and of those it runs itself."""
    parts: list[str] = []
    for part in PurePosixPath(lab_path).parent.joinpath(target.strip().strip("\"'")).parts:
        if part == ".." and parts:
            parts.pop()
        elif part != ".":
            parts.append(part)
    path = "/".join(parts)
    book = all_notebooks.get(path)
    if not book or path in seen:
        raise CheckError(f"This lab starts “{target}”, which is not part of the course.")
    found = []
    for cell in notebooks.cells(book["source"], book["language"]):
        if cell["kind"] == "run":
            found += _setup(all_notebooks, path, cell["code"], (*seen, path))
        elif cell["kind"] in ("sql", "python"):
            found.append(cell)
    return found


def _made_by_hand(originals: dict) -> set[str]:
    """Tables that come from demos only, so a lab that reads them needs the student's own copy."""
    made: dict[bool, set[str]] = {True: set(), False: set()}
    for path, book in originals.items():
        if "/Includes/" not in f"/{path}":
            is_lab = bool(labs.LAB.match(path.rsplit("/", 1)[-1]))
            made[is_lab] |= {n.lower() for n in CREATES.findall(book["source"])}
    return made[False] - made[True]


def _file(path: str, lab: str, original: dict, student: dict) -> dict | None:
    """The file a lab wants code in, if it isn't the notebook itself."""
    if lab not in built.FILES:
        return None
    where = str(PurePosixPath(path).parent / built.FILES[lab])
    return {
        "name": where.rsplit("/", 1)[-1],
        "original": text(original.get(where, "")),
        "student": text(student.get(where, "")),
    }


def prepare(
    original_files: dict[str, str], student_files: dict[str, str]
) -> tuple[list[dict], dict[str, str]]:
    """Return (the labs to run and review, the plain files they need)."""
    originals, plain = split(original_files)
    students, student_plain = split(student_files)
    by_hand = _made_by_hand(originals)
    prepared = []
    for path, book in sorted(originals.items(), key=lambda item: item[0].rsplit("/", 1)[-1]):
        name = path.rsplit("/", 1)[-1]
        if not labs.LAB.match(name):
            continue
        original = notebooks.cells(book["source"], book["language"])
        theirs = students.get(path)
        student = notebooks.cells(theirs["source"], theirs["language"]) if theirs else []
        place = notebooks.match(original, student)
        tasks = [i for i, cell in enumerate(original) if notebooks.is_task(cell)]
        origin = {j: i for i, spots in place.items() for j in spots}
        same = {
            spots[0] for i, spots in place.items() if len(spots) == 1 and student[spots[0]] == original[i]
        }
        code = "\n".join(c["code"] for c in original if c["kind"] in ("sql", "python"))
        cells, prefix, problem = [], "", ""
        for j, cell in enumerate(student):
            entry = cell | {"blank": notebooks.is_blank(cell), "original": j in same}
            if cell["kind"] == "run":
                try:
                    entry["setup"] = _setup(originals, path, cell["code"])
                    source = "\n".join(c["code"] for c in entry["setup"])
                    found = PREFIX.search(source)
                    if not found or not FORCED.search(source):
                        # Without this the lab would run in the student's own catalog and change their tables.
                        raise CheckError("We can't run this lab yet, because its setup is new to us.")
                    prefix = prefix or found[1]
                except CheckError as e:
                    problem = str(e)
            cells.append(entry)
        prepared.append(
            {
                "name": name,
                "built": name in built.LABS,
                "file": _file(path, name, plain, student_plain),
                "folder": str(PurePosixPath(path).parent),
                "missing": not theirs,
                "problem": problem,
                "real_prefix": prefix,
                "own_tables": bool({n.lower() for n in READS.findall(code)} & by_hand),
                "cells": cells,
                "original": original,
                "tasks": tasks,
                "place": place,
                "origin": origin,
            }
        )
    # A lab without a setup cell still gets the catalog name of the course, so that names a student typed
    # out are pointed to the check's own catalog.
    usual = next((lab["real_prefix"] for lab in prepared if lab["real_prefix"]), "")
    for lab in prepared:
        lab["real_prefix"] = lab["real_prefix"] or usual
    keep = {p: c for p, c in student_plain.items() if "Includes" not in p.split("/") or p not in plain}
    return prepared, plain | keep


# Running it in the student's workspace


class Workspace:
    def __init__(self, host: str, token: str):
        self.client = httpx.AsyncClient(
            base_url=f"https://{host}/api/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
            follow_redirects=False,
        )

    async def call(self, method: str, path: str, **kwargs) -> dict:
        for attempt in range(4):
            try:
                r = await self.client.request(method, path, **kwargs)
            except httpx.HTTPError as e:
                log.event("databricks_call_failed", call=path, error=repr(e))
                # A run that may have been started must not be started twice.
                if attempt == 3 or path.endswith("runs/submit"):
                    raise CheckError("Databricks didn't answer. Try again in a few minutes.") from e
            else:
                if r.status_code == 200:
                    return r.json()
                log.event("databricks_call_failed", call=path, http_status=r.status_code, answer=r.text[:300])
                if r.status_code in (401, 403):
                    raise CheckError(
                        "Your token can't run notebooks any more. Hand in a new one below, then try again."
                    )
                if r.status_code < 500 and r.status_code != 429:
                    raise CheckError("Databricks refused to run your labs. Ask Zoltan to look at it.")
                if attempt == 3:
                    raise CheckError("Databricks is having trouble. Try again later.")
            await asyncio.sleep(2 * 3**attempt)
        raise AssertionError

    async def start(self, home: str, run_name: str, plan: dict, plain: dict[str, str]) -> tuple[int, str]:
        folder = f"{home}/.de2-verify/{run_name}"
        try:
            return await self._start(folder, plan, plain), folder
        except CheckError:
            await self.clean(folder)
            raise

    async def _start(self, folder: str, plan: dict, plain: dict[str, str]) -> int:
        contents = plain | {"plan.json": base64.b64encode(json.dumps(plan).encode()).decode()}
        parents = {str(PurePosixPath(p).parent) for p in contents} | {lab["folder"] for lab in plan["labs"]}
        for parent in sorted(parents):
            await self.call(
                "POST", "2.0/workspace/mkdirs", json={"path": str(PurePosixPath(folder) / parent)}
            )
        for path, content in contents.items():
            body = {"path": f"{folder}/{path}", "format": "AUTO", "content": content, "overwrite": True}
            await self.call("POST", "2.0/workspace/import", json=body)
        driver = {
            "path": f"{folder}/check",
            "format": "SOURCE",
            "language": "PYTHON",
            "content": base64.b64encode(DRIVER.read_bytes()).decode(),
            "overwrite": True,
        }
        await self.call("POST", "2.0/workspace/import", json=driver)
        task = {
            "task_key": "check",
            "notebook_task": {"notebook_path": f"{folder}/check", "source": "WORKSPACE"},
        }
        run = await self.call(
            "POST",
            "2.2/jobs/runs/submit",
            json={
                "run_name": "Data Engineering 2 check",
                "tasks": [task],
                "timeout_seconds": RUN_SECONDS + 900,
            },
        )
        return run["run_id"]

    async def finish(self, run_id: int, every: float = 10) -> dict:
        while True:
            run = await self.call("GET", "2.2/jobs/runs/get", params={"run_id": run_id})
            state = run.get("state", {})
            if state.get("life_cycle_state") in ("TERMINATED", "SKIPPED", "INTERNAL_ERROR"):
                break
            await asyncio.sleep(every)
        log.event("check_run_ended", run=run_id, state=state)
        output = {}
        if run.get("tasks"):
            output = await self.call(
                "GET", "2.2/jobs/runs/get-output", params={"run_id": run["tasks"][0]["run_id"]}
            )
        result = output.get("notebook_output", {}).get("result")
        if not result:
            reason = (output.get("error") or state.get("state_message") or "It gave no reason.")[:300]
            raise CheckError(f"Databricks stopped the run of your labs. It said: {reason}")
        return json.loads(result)

    async def clean(self, folder: str) -> None:
        if re.fullmatch(r"/Users/[^/]+/\.de2-verify/de2_verify_[0-9a-f]{12}", folder):
            try:
                await self.call("POST", "2.0/workspace/delete", json={"path": folder, "recursive": True})
            except CheckError:
                log.event("check_folder_left_behind", folder=folder)


async def find_home(host: str, token: str, folder: str) -> str:
    try:
        return await labs.home(host, token, folder)
    except labs.HandInError as e:
        raise CheckError(str(e)) from e
    except httpx.HTTPError as e:
        log.event("home_not_found", error=repr(e))
        raise CheckError("Databricks didn't answer. Try again in a few minutes.") from e


def run_plan(prepared: list[dict], catalog: str, leftovers: list[str]) -> dict:
    keys = ("name", "folder", "real_prefix", "own_tables", "cells")
    runnable = [
        {k: lab[k] for k in keys}
        for lab in prepared
        if not (lab["missing"] or lab["problem"] or lab["built"] or is_git_lab(lab["name"]))
    ]
    look_at = [
        {"name": lab["name"], "real_prefix": lab["real_prefix"], "queries": built.QUERIES[lab["name"]]}
        for lab in prepared
        if lab["name"] in built.QUERIES
    ]
    return {
        "catalog": catalog,
        "leftovers": leftovers,
        "seconds": RUN_SECONDS,
        "labs": runnable,
        "built": look_at,
    }


# The report

NOT_RUN = {"status": "not run", "error": "", "output": "", "ms": 0}


def is_git_lab(name: str) -> bool:
    """The lab with no code in it: its result is a repository on GitHub."""
    return "github" in name.lower()


def _for_review(lab: dict, results: dict) -> dict:
    """Cells are numbered from 1, in the order of the original notebook."""
    tasks = []
    for i in lab["tasks"]:
        mine = lab["place"].get(i, [])
        tasks.append({"cell": i + 1, "code": "\n\n".join(lab["cells"][j]["code"] for j in mine)})
    run = []
    for j, cell in enumerate(lab["cells"]):
        if cell["kind"] != "text":
            i = lab["origin"].get(j)
            run.append({"cell": i + 1 if i is not None else None} | results.get(j, NOT_RUN))
    original = [{"cell": i + 1, "text": notebooks.plain_text(c)} for i, c in enumerate(lab["original"])]
    return {"name": lab["name"], "original": original, "tasks": tasks, "run": run}


async def _report_built(
    lab: dict, report: dict, answer: dict, limit: asyncio.Semaphore
) -> tuple[dict, float]:
    """A lab whose result is a job or a pipeline, sometimes with code in a file."""
    name, file = lab["name"], lab["file"]
    if name in built.JOBS:
        steps = built.job_steps(name, answer["jobs"])
    else:
        steps = built.table_steps(name, answer.get("facts", {}).get(name, {}))
    report |= {"steps": steps, "problem": "", "built": True}
    if not file:
        return report, 0
    # As in a notebook: untouched, or only comments where the statement should be.
    code = re.sub(r"--[^\n]*", "", file["student"]).split()
    blank = code == re.sub(r"--[^\n]*", "", file["original"]).split()
    seen = "\n".join(f"{'yes' if s['done'] else 'no'}: {s['text']}" for s in steps)
    verdict, cost = {}, 0.0
    if file["student"]:
        result = {
            "cell": 1,
            "status": "ran as the student's own pipeline, if the answers are yes",
            "error": "",
            "output": seen,
        }
        try:
            async with limit:
                found, cost = await review.review(
                    {
                        "name": name,
                        "original": [{"cell": 1, "text": file["original"]}],
                        "tasks": [{"cell": 1, "code": file["student"]}],
                        "run": [result],
                    }
                )
            verdict = next((c for c in found["cells"] if c["cell"] == 1), {})
            report |= {"reviewed": True, "later": found["later"], "tampering": found["tampering"]}
        except review.ReviewError:
            pass
    report["tasks"] = [
        {
            "cell": 1,
            "file": file["name"],
            "task": verdict.get("task", ""),
            "solution": "not solved" if blank else verdict.get("solution", "not reviewed"),
            "comment": verdict.get("comment", "not reviewed"),
            "why": verdict.get("why", ""),
            "run": "not run",
            "error": "",
        }
    ]
    return report, cost


async def _report_lab(
    lab: dict, ran: dict | None, limit: asyncio.Semaphore, repo: str | None, answer: dict
) -> tuple[dict, float]:
    results = {int(j): r for j, r in ran["cells"].items()} if ran else {}
    report = {
        "name": lab["name"],
        "problem": lab["problem"],
        "own_tables": bool(ran and ran["own_tables"]),
        "reviewed": False,
        "later": "",
        "tampering": False,
        "tasks": [],
        "others": [],
        "steps": [],
    }
    if lab["built"]:
        return await _report_built(lab, report, answer, limit)
    if is_git_lab(lab["name"]):
        if not repo:
            return report | {
                "problem": "Add the link to your GitHub repository on your page, then verify again."
            }, 0
        found, problem = await github.steps(repo)
        return report | {"steps": found, "problem": problem}, 0
    if lab["missing"]:
        report["problem"] = "This lab is not in what you handed in."
    verdicts, cost = {}, 0.0
    if lab["tasks"] and not lab["missing"]:
        try:
            async with limit:
                answer, cost = await review.review(_for_review(lab, results))
            verdicts = {c["cell"]: c for c in answer["cells"]}
            report |= {"reviewed": True, "later": answer["later"], "tampering": answer["tampering"]}
        except review.ReviewError:
            pass
    used = set()
    for i in lab["tasks"]:
        mine = lab["place"].get(i, [])
        used |= set(mine)
        outcome = [results.get(j, NOT_RUN) for j in mine] or [NOT_RUN]
        worst = min(outcome, key=lambda r: ("failed", "not run", "worked").index(r["status"]))
        verdict = verdicts.get(i + 1, {})
        blank = not mine or any(lab["cells"][j]["blank"] for j in mine)
        report["tasks"].append(
            {
                "cell": i + 1,
                "task": verdict.get("task", ""),
                # A placeholder that is still there is a fact, whatever the review says.
                "solution": "not solved" if blank else verdict.get("solution", "not reviewed"),
                "comment": verdict.get("comment", "not reviewed"),
                "why": verdict.get("why", ""),
                "run": worst["status"],
                "error": worst["error"],
            }
        )
    for j, cell in enumerate(lab["cells"]):
        result = results.get(j, NOT_RUN)
        if j not in used and result["status"] == "failed":
            i = lab["origin"].get(j)
            report["others"].append(
                {
                    "cell": i + 1 if i is not None else None,
                    "setup": cell["kind"] == "run",
                    "code": cell["code"][:300],
                    "error": result["error"],
                }
            )
    return report, cost


def totals(reports: list[dict]) -> dict:
    tasks = [t for lab in reports for t in lab["tasks"]]
    steps = [s for lab in reports for s in lab["steps"]]
    return {
        "steps": len(steps),
        "steps_done": sum(s["done"] for s in steps),
        "tasks": len(tasks),
        "solved": sum(t["solution"] == "solved" for t in tasks),
        "wrong": sum(t["solution"] == "wrong" for t in tasks),
        "not_solved": sum(t["solution"] == "not solved" for t in tasks),
        "need_comment": sum(t["comment"] != "not needed" for t in tasks),
        "good_comments": sum(t["comment"] == "good" for t in tasks),
        "failed": sum(t["run"] == "failed" for t in tasks) + sum(len(lab["others"]) for lab in reports),
    }


async def report(prepared: list[dict], answer: dict, repo: str | None = None) -> tuple[dict, float]:
    ran = {lab["name"]: lab for lab in answer["labs"]}
    limit = asyncio.Semaphore(4)
    done = await asyncio.gather(
        *(_report_lab(lab, ran.get(lab["name"]), limit, repo, answer) for lab in prepared)
    )
    reports = [r for r, _ in done]
    to_review = [
        lab
        for lab in prepared
        if (lab["file"] and lab["file"]["student"])
        or (lab["tasks"] and not lab["missing"] and not lab["built"])
    ]
    if to_review and not any(r["reviewed"] for r in reports):
        raise CheckError("Your labs ran, but the review isn't available right now. Try again later.")
    return {"labs": reports, "problem": answer["problem"], "totals": totals(reports)}, sum(c for _, c in done)


async def check(store, entry: dict, check_id: int) -> None:
    """Run one check from start to end, or pick it up again after a restart. Never raises."""
    row = store.check(check_id)
    log.bind(entry=entry["id"], student=entry["email"])
    workspace, folder = None, row["folder"]
    try:
        original, handed_in = store.original_files(row["week"]), store.handin_files(row["handin_id"])
        prepared, plain = prepare(original, handed_in)
        workspace = Workspace(entry["host"], store.decrypt(entry))
        run_id = row["run_id"]
        left = [c for c in store.checks(entry["id"]) if not c["dropped"] and c["status"] != "running"]
        plan = run_plan(prepared, row["catalog"], [c["catalog"] for c in left])
        to_run = bool(plan["labs"] or plan["built"])
        if to_run and not run_id:
            store.update_check(check_id, stage="Starting your notebooks")
            home = await find_home(
                entry["host"], store.decrypt(entry), store.originals()[row["week"]]["folder"]
            )
            run_id, folder = await workspace.start(home, row["catalog"], plan, plain)
            store.update_check(check_id, run_id=run_id, folder=folder, stage="Running your notebooks")
            log.event("check_started", check=check_id, week=row["week"], run=run_id, labs=len(plan["labs"]))
        answer = {"labs": [], "problem": "", "dropped": [row["catalog"]]}
        if to_run:
            answer = await workspace.finish(run_id)
        if any(lab["name"] in built.JOBS for lab in prepared):
            store.update_check(check_id, stage="Looking at your jobs")
            answer["jobs"] = await built.jobs(workspace.call)
        log.event(
            "check_ran",
            check=check_id,
            problem=answer["problem"],
            cells=[[r["status"] for r in lab["cells"].values()].count("failed") for lab in answer["labs"]],
        )
        store.mark_dropped(answer["dropped"])
        store.update_check(check_id, stage="Reviewing your solutions")
        found, cost = await report(prepared, answer, store.repos(entry["id"]).get(row["week"]))
        store.update_check(check_id, status="done", stage="Done", report=json.dumps(found), cost=cost)
        log.event("check_done", check=check_id, week=row["week"], dollars=round(cost, 3), **found["totals"])
    except CheckError as e:
        store.update_check(check_id, status="failed", stage=str(e))
        log.event("check_failed", check=check_id, reason=str(e))
    except Exception as e:  # noqa: BLE001
        store.update_check(
            check_id, status="failed", stage="Something went wrong on our side. Try again later."
        )
        log.event("check_crashed", check=check_id, error=repr(e), trace=traceback.format_exc()[-1500:])
    finally:
        if workspace:
            if folder:
                await workspace.clean(folder)
            await workspace.client.aclose()
