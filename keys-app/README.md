# Key hand-in app

A Starlette app with a SQLite database. Students hand in a Databricks token, and the teacher sees who did and manages the entries.

| Page | Path | Shows tokens |
| --- | --- | --- |
| Hand-in form | `/hand-in/<form secret>` | No |
| A student's own entry | `/me/<personal link>` | No |
| Submissions | `/submissions/<list secret>` | No |
| Admin | `/de2-admin/<admin secret>` | On request |

- Tokens are encrypted with `DE2_ENCRYPTION_KEY` before they are stored. Losing that key means losing the tokens.
- Each student gets a personal personal link after handing in. Only its hash is stored, so a lost link is replaced from the admin page, not recovered.
- A token is checked with one read-only call to the workspace. Only Databricks workspace addresses are contacted.
- The admin page answers only on `DE2_ADMIN_HOST`.
- The secrets are part of the URLs, so keep access logs off.

## Run it locally

Copy `.env.example` to `.env`, fill in the values, then:

```bash
uv run --env-file .env uvicorn app:create_app --factory --port 8000 --no-access-log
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
