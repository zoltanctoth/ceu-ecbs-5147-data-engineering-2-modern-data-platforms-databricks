# Key hand-in app

A Starlette app with a SQLite database. Students hand in a Databricks token, and the teacher sees who did and manages the entries.

| Page | Path | Shows tokens |
| --- | --- | --- |
| Hand-in form | `/hand-in/<form secret>` | No |
| A student's own labs and key | `/me/<personal link>` | No |
| Submissions | `/submissions/<list secret>` | No |
| Admin | `/admin` with a password, or `/de2-admin/<admin secret>` | On request |

- Tokens are encrypted with `DE2_ENCRYPTION_KEY` before they are stored. Losing that key means losing the tokens.
- Each student gets a personal link after handing in. Only its hash is stored, so a lost link is replaced from the admin page, not recovered.
- The link and the workspace address are also emailed to the student. If that fails, handing in still works.
- A token is checked with one read-only call to the workspace. Only Databricks workspace addresses are contacted.
- The admin page answers only on `DE2_ADMIN_HOST`. `/admin` uses HTTP basic auth with `DE2_ADMIN_USER` and `DE2_ADMIN_PASSWORD`, and is off while one of them is empty. After 10 wrong passwords an IP address waits 15 minutes.
- The secrets are part of the URLs, so keep the web server's own access log off. The app writes its own log instead.

## Handing in labs

- Each week has a course, which is the name of a folder in the student's workspace, and a deadline. Both are set on the admin page. `labs.py` has the starting values.
- Handing in copies the whole course folder into the database, images left out. Every hand-in is kept, and the latest one counts.
- Until the deadline students can hand in any number of times. After it, only those who haven't handed in that week yet, and it is marked late.
- Labs are the notebooks whose name starts with `Lab`, after an optional number. The receipt lists cells that still have a `<FILL_IN>` placeholder.
- A token needs the scopes `workspace` and `jobs`.
- A student who deletes their key keeps their link and hand-ins. Deleting a student on the admin page removes everything.

## Verifying labs

Students start a check themselves, after handing in. It is feedback, not a grade. Each student has 3 checks per week, and a check that breaks off doesn't count.

1. `verify.py` compares the hand-in with the plain notebooks of the course, which the admin saves once with "Save as plain notebooks" under a student whose labs are unsolved.
2. It uploads a copy to `.de2-verify` in the student's home folder and runs it as one serverless job. `driver.py` runs inside that job and goes through the labs cell by cell: an error doesn't stop the cells after it, and cells that still have a placeholder are skipped.
3. Claude reviews the code and the comments of every lab (`review.py`). All counts in the report are made by our code, not by the review.

What keeps the student's tables safe:

- The setup always comes from the plain notebooks, and points to a new catalog `de2_verify_<random>`. The catalog and the copied folder are deleted after the run. If a run dies half way, the next check deletes what it left.
- Labs that use tables from a lesson's hand-made job or pipeline read the student's own catalog. There only reading statements run.
- A lab whose setup we don't recognize is not run at all.

The labs of weeks 3 and 4 are built by clicking, so `built.py` checks their results instead: the jobs and their runs over the API, and the tables of the pipelines with reading queries. Their notebooks never run, because they would create jobs and pipelines. If a course changes the names of its jobs, tables or labs, change them there too.

The Git lab has no code. Students save a link to their public repository, and `github.py` looks for the README, the pull request and the merge.

`DE2_REVIEW_MODEL` is a family such as `sonnet`. Every review asks the API for the newest model of that family, so a new release is used without a deploy.

Verify stays hidden until `DE2_ANTHROPIC_API_KEY` and `DE2_REVIEW_MODEL` are set and plain notebooks are saved.

## Run it locally

Copy `.env.example` to `.env`, fill in the values, then:

```bash
uv run --env-file .env uvicorn app:create_app --factory --port 8000 --no-access-log
```

## Logs

Every request, form check, Databricks call, change, admin action and browser error is one JSON line, on stdout and in `/data/logs/app.log`. The file starts anew each day and is kept for 90 days. All lines of one request share a `request` id, which is also in the `X-Request-ID` response header.

Tokens and secret links are masked. Emails, IP addresses and workspace addresses are logged.

```bash
docker exec de2-keys cat /data/logs/app.log | jq -c 'select(.student == "name@student.ceu.edu")'
```

## Test

```bash
uv run pytest
```

## Build the image

```bash
docker build --platform linux/amd64 -t de2-keys .
```

It listens on port 8000 and keeps its database in `/data`.
