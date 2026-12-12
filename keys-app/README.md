# Key hand-in app

A Starlette app with a SQLite database. Students hand in a Databricks token, and the teacher sees who did and manages the entries.

| Page | Path | Shows tokens |
| --- | --- | --- |
| Hand-in form | `/hand-in/<form secret>` | No |
| A student's own labs and key | `/me/<personal link>` | No |
| Submissions | `/submissions/<list secret>` | No |
| Admin | `/de2-admin/<admin secret>` | On request |

- Tokens are encrypted with `DE2_ENCRYPTION_KEY` before they are stored. Losing that key means losing the tokens.
- Each student gets a personal link after handing in. Only its hash is stored, so a lost link is replaced from the admin page, not recovered.
- The link and the workspace address are also emailed to the student. If that fails, handing in still works.
- A token is checked with one read-only call to the workspace. Only Databricks workspace addresses are contacted.
- The admin page answers only on `DE2_ADMIN_HOST`.
- The secrets are part of the URLs, so keep the web server's own access log off. The app writes its own log instead.

## Handing in labs

- Each week has a course, which is the name of a folder in the student's workspace, and a deadline. Both are set on the admin page. `labs.py` has the starting values.
- Handing in copies the whole course folder into the database, images left out. Every hand-in is kept, and the latest one counts.
- Until the deadline students can hand in any number of times. After it, only those who haven't handed in that week yet, and it is marked late.
- Labs are the notebooks whose name starts with `Lab`, after an optional number. The receipt lists cells that still have a `<FILL_IN>` placeholder.
- A token needs the scopes `workspace`, `jobs` and `scim`.
- A student who deletes their key keeps their link and hand-ins. Deleting a student on the admin page removes everything.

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
