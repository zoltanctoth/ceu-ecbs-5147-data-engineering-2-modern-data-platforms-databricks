"""Labs whose result is a job or a pipeline that the student builds by clicking, not code in the notebook.

Their notebooks are not run: they would create jobs and pipelines in the student's workspace. Instead we look at
what the student built: jobs over the API, and the pipelines' tables with queries that only read.
"""

FIRST_JOB = "05 Lab - Create your First Job"
IF_ELSE = "10 Lab - Adding If-Else Task and Automating your Job"
MODULAR = "15 BONUS LAB - Modular Orchestration"
PIPELINE = "08 Lab - Create a Pipeline"
CDC = "14 Bonus Lab - AUTO CDC INTO with SCD Type 1"

# The start of the job's name. The course adds the student's catalog to it.
JOBS = {FIRST_JOB: "lab_05_bank_job", IF_ELSE: "lab_10_bank_job", MODULAR: "lab_15_bank_job"}
HELPER = "lab_15_run_job"
# Code the student writes in a file next to the notebook.
FILES = {CDC: "14 - CDC Lab Starter Project/cdc_type_1_pipeline/cdc_employees.sql"}

BRONZE, SILVER = "sdp_lab_1_bronze.employees_bronze_lab08", "sdp_lab_2_silver.employees_silver_lab08"
COUNTRY, SALARY = (
    "sdp_lab_3_gold.employees_by_country_gold_lab08",
    "sdp_lab_3_gold.salary_by_department_gold_lab08",
)
CURRENT = "sdp_lab_2_silver.current_employees_silver_demo14"
KINDS = "SELECT concat(table_schema, '.', table_name), table_type FROM {catalog}.information_schema.tables WHERE table_name LIKE '%lab08' OR table_name LIKE '%demo14'"
QUERIES = {
    PIPELINE: {
        "kinds": KINDS,
        "bronze": f"SELECT count(*), count(DISTINCT raw_file_name) FROM {{catalog}}.{BRONZE}",
        "silver": f"SELECT count(*), count_if(EmployeeID IS NULL) FROM {{catalog}}.{SILVER}",
        "country": f"SELECT count(*) FROM (SELECT Country, sum(Salary) AS s FROM {{catalog}}.{SILVER} GROUP BY Country) AS a FULL JOIN {{catalog}}.{COUNTRY} AS b ON a.Country <=> b.Country WHERE NOT (a.s <=> b.TotalSalary)",
        "salary": f"SELECT count(*) FROM (SELECT Department, sum(Salary) AS s FROM {{catalog}}.{SILVER} GROUP BY Department) AS a FULL JOIN {{catalog}}.{SALARY} AS b ON a.Department <=> b.Department WHERE NOT (a.s <=> b.TotalSalary)",
    },
    CDC: {
        "kinds": KINDS,
        "rows": f"SELECT CAST(EmployeeID AS INT), CAST(Salary AS INT) FROM {{catalog}}.{CURRENT}",
    },
}
LABS = {*JOBS, *QUERIES}


def step(text: str, done) -> dict:
    return {"text": text, "done": bool(done)}


# Jobs


async def jobs(call) -> list[dict]:
    """The lab jobs of a workspace, each with its settings and its latest runs. `call` is Workspace.call."""
    found, page = [], {}
    while True:
        answer = await call("GET", "2.2/jobs/list", params={"limit": 100, **page})
        for job in answer.get("jobs", []):
            name = job.get("settings", {}).get("name", "").strip().lower()
            if name.startswith((*JOBS.values(), HELPER)):
                found.append({"id": job["job_id"], "name": name})
        if not answer.get("next_page_token") or len(found) > 20:
            break
        page = {"page_token": answer["next_page_token"]}
    for job in found:
        job["settings"] = (await call("GET", "2.2/jobs/get", params={"job_id": job["id"]}))["settings"]
        runs = await call("GET", "2.2/jobs/runs/list", params={"job_id": job["id"], "limit": 25})
        job["runs"] = runs.get("runs", [])
        if job["name"].startswith(JOBS[MODULAR]):
            for run in [r for r in job["runs"] if _succeeded(r)][:5]:
                details = await call(
                    "GET", "2.2/jobs/runs/get", params={"run_id": run["run_id"], "include_history": "true"}
                )
                run["repaired"] = any(h.get("type") == "REPAIR" for h in details.get("repair_history", []))
    return found


def _succeeded(run: dict) -> bool:
    return run.get("state", {}).get("result_state") == "SUCCESS"


def _task(tasks: list[dict], number: str) -> dict:
    """The task that runs a notebook of the course, such as 5.1. Empty if there is none."""
    for t in tasks:
        path = t.get("notebook_task", {}).get("notebook_path", "")
        if path.rsplit("/", 1)[-1].startswith(f"{number} -"):
            return t
    return {}


def _after(task: dict, *others: dict) -> bool:
    """True if a task depends on exactly these others."""
    needed = {o.get("task_key") for o in others}
    return None not in needed and {d["task_key"] for d in task.get("depends_on", [])} == needed


def _first_job(job: dict, _) -> list[dict]:
    tasks = job["settings"].get("tasks", [])
    load, borrowers, loans = (_task(tasks, n) for n in ("5.1", "5.2", "5.3"))
    return [
        step("The job has a task for each of the three notebooks", load and borrowers and loans),
        step("The borrower and loan tasks both depend only on the first task", _after(borrowers, load) and _after(loans, load)),
        step("The job ran successfully", any(map(_succeeded, job["runs"]))),
    ]  # fmt: skip


def _if_else(job: dict, _) -> list[dict]:
    tasks, settings = job["settings"].get("tasks", []), job["settings"]
    question = next((t for t in tasks if "risk_flag" in str(t.get("condition_task", ""))), {})

    def branch(number, outcome):
        return question and any(
            d["task_key"] == question["task_key"] and str(d.get("outcome")).lower() == outcome
            for d in _task(tasks, number).get("depends_on", [])
        )

    ran_alone = any(r.get("trigger") in ("PERIODIC", "PERIODIC_TRIGGER") for r in job["runs"])
    on = settings.get("schedule") or settings.get("trigger") or settings.get("continuous")
    return [
        step("An If/else task checks risk_flag after the loan task", question and _after(question, _task(tasks, "5.3"))),
        step("The high risk notebook runs when the condition is true", branch("10.1", "true")),
        step("The low risk notebook runs when the condition is false", branch("10.2", "false")),
        step("The job ran successfully", any(map(_succeeded, job["runs"]))),
        step("The schedule started the job at least once", ran_alone),
        step("The schedule is deleted again", ran_alone and not on),
    ]  # fmt: skip


def _modular(job: dict, all_jobs: list[dict]) -> list[dict]:
    tasks = job["settings"].get("tasks", [])
    helpers = {
        j["id"]
        for j in all_jobs
        if j["name"].startswith(HELPER) and _task(j["settings"].get("tasks", []), "15.2")
    }
    high, borrowers = _task(tasks, "15.1"), _task(tasks, "5.2")
    low = next((t for t in tasks if t.get("run_job_task", {}).get("job_id") in helpers), {})
    return [
        step("Lab_15_Run_Job runs the low risk notebook of lesson 15", helpers),
        step("The main job runs the high risk notebook after the high risk and borrower tasks", high and _after(high, _task(tasks, "10.1"), borrowers)),
        step("That task has the parameter should_fail", "should_fail" in high.get("notebook_task", {}).get("base_parameters", {})),
        step("The main job starts Lab_15_Run_Job after the low risk and borrower tasks", low and _after(low, _task(tasks, "10.2"), borrowers)),
        step("You repaired the failed run, and it succeeded", any(r.get("repaired") for r in job["runs"])),
    ]  # fmt: skip


def job_steps(lab: str, all_jobs: list[dict]) -> list[dict]:
    """If a student has several jobs for a lab, the best one counts."""
    look = {FIRST_JOB: _first_job, IF_ELSE: _if_else, MODULAR: _modular}[lab]
    mine = [j for j in all_jobs if j["name"].startswith(JOBS[lab])]
    nothing = {"id": None, "name": "", "settings": {}, "runs": []}
    best = max((look(j, all_jobs) for j in mine or [nothing]), key=lambda s: sum(x["done"] for x in s))
    return [step(f"There is a job called {JOBS[lab].title()}_…", mine), *best]


# Pipelines


def table_steps(lab: str, facts: dict[str, list | None]) -> list[dict]:
    """`facts` has the rows of each query, or None if it failed, mostly because the table isn't there."""
    kinds = {name: kind for name, kind in facts.get("kinds") or []}

    def is_a(table, kind):
        return kinds.get(table) == kind

    def numbers(key, columns=1):
        rows = facts.get(key)
        return [int(v) for v in rows[0]] if rows else [0] * columns

    if lab == PIPELINE:
        (read, sources), (kept, without_id) = numbers("bronze", 2), numbers("silver", 2)
        streams = is_a(SILVER, "STREAMING_TABLE")
        return [
            step("The bronze table is a streaming table with data from the CSV file", is_a(BRONZE, "STREAMING_TABLE") and read),
            step("The silver table is a streaming table with data", streams and kept),
            step("The expectation dropped the row without an EmployeeID", streams and kept and not without_id),
            step("Employees by country is a materialized view with the right totals", is_a(COUNTRY, "MATERIALIZED_VIEW") and facts.get("country") and numbers("country") == [0]),
            step("Salary by department is a materialized view with the right totals", is_a(SALARY, "MATERIALIZED_VIEW") and facts.get("salary") and numbers("salary") == [0]),
            step("Challenge: the pipeline also loaded the second CSV file", sources > 1),
        ]  # fmt: skip
    rows = [(r[0] and int(r[0]), r[1] and int(r[1])) for r in facts.get("rows") or []]
    ids = [i for i, _ in rows]
    return [
        step("current_employees_silver_demo14 is a streaming table with data", is_a(CURRENT, "STREAMING_TABLE") and rows),
        step("Every employee is there only once, and none without an ID", rows and None not in ids and len({*ids}) == len(ids)),
        step("Employee 1, who left, is gone", rows and 1 not in ids),
        step("Employee 3 has the new salary", (3, 100000) in rows),
        step("Challenge: the third CSV file is applied too", 8 in ids and not {2, 6} & {*ids}),
    ]  # fmt: skip
