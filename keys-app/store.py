"""SQLite storage. Tokens are encrypted, edit links are stored only as hashes."""

import hashlib
import json
import secrets
import sqlite3
import zlib
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet

import labs

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    token BLOB NOT NULL,
    status TEXT NOT NULL,
    edit_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS courses (
    week INTEGER PRIMARY KEY,
    folder TEXT NOT NULL,
    deadline TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL,
    week INTEGER NOT NULL,
    folder TEXT NOT NULL,
    late INTEGER NOT NULL,
    labs TEXT NOT NULL,
    files BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS originals (
    week INTEGER PRIMARY KEY,
    folder TEXT NOT NULL,
    files BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL,
    handin_id INTEGER NOT NULL,
    week INTEGER NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    catalog TEXT NOT NULL,
    run_id INTEGER,
    folder TEXT,
    dropped INTEGER NOT NULL DEFAULT 0,
    report TEXT,
    cost REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS repos (
    entry_id INTEGER NOT NULL,
    week INTEGER NOT NULL,
    repo TEXT NOT NULL,
    PRIMARY KEY (entry_id, week)
);
CREATE INDEX IF NOT EXISTS checks_entry ON checks (entry_id, week);
CREATE INDEX IF NOT EXISTS handins_entry ON handins (entry_id, week)
"""


class EmailTaken(Exception):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _hash(edit_token: str) -> str:
    return hashlib.sha256(edit_token.encode()).hexdigest()


class Store:
    def __init__(self, path: Path, key: str):
        self.path = path
        self.fernet = Fernet(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)
            db.executemany(
                "INSERT OR IGNORE INTO courses VALUES (?, ?, ?)",
                [(week, *values) for week, values in labs.DEFAULTS.items()],
            )

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete = ON")  # overwrite deleted rows on disk
        try:
            with db:
                yield db
        except sqlite3.IntegrityError as e:
            if "entries.email" in str(e):
                raise EmailTaken from e
            raise
        finally:
            db.close()

    def all(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM entries ORDER BY email").fetchall()
        return [dict(r) for r in rows]

    def get(self, entry_id: int) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return dict(row) if row else None

    def by_edit_token(self, edit_token: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM entries WHERE edit_hash = ?", (_hash(edit_token),)).fetchone()
        return dict(row) if row else None

    def email_exists(self, email: str) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM entries WHERE email = ?", (email,)).fetchone() is not None

    def decrypt(self, entry: dict) -> str:
        return self.fernet.decrypt(entry["token"]).decode()

    def add(self, email: str, host: str, token: str, status: str) -> str:
        """Store a new entry and return its edit token, which cannot be read back later."""
        edit_token, now = secrets.token_urlsafe(32), _now()
        with self._db() as db:
            db.execute(
                "INSERT INTO entries (email, host, token, status, edit_hash, created_at, updated_at, checked_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (email, host, self.fernet.encrypt(token.encode()), status, _hash(edit_token), now, now, now),
            )
        return edit_token

    def update(self, entry_id: int, email: str, host: str, token: str, status: str) -> None:
        now = _now()
        with self._db() as db:
            db.execute(
                "UPDATE entries SET email = ?, host = ?, token = ?, status = ?, updated_at = ?, checked_at = ?"
                " WHERE id = ?",
                (email, host, self.fernet.encrypt(token.encode()), status, now, now, entry_id),
            )

    def set_status(self, entry: dict, status: str) -> None:
        with self._db() as db:
            # Matching on the token too: the student may have replaced it while the check was running.
            db.execute(
                "UPDATE entries SET status = ?, checked_at = ? WHERE id = ? AND token = ?",
                (status, _now(), entry["id"], entry["token"]),
            )

    def reset_edit_token(self, entry_id: int) -> str:
        edit_token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("UPDATE entries SET edit_hash = ? WHERE id = ?", (_hash(edit_token), entry_id))
        return edit_token

    def forget_token(self, entry_id: int) -> None:
        """Drop the token but keep the student, their link and what they handed in."""
        with self._db() as db:
            db.execute(
                "UPDATE entries SET token = ?, status = 'deleted', updated_at = ? WHERE id = ?",
                (self.fernet.encrypt(b""), _now(), entry_id),
            )

    def courses(self) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM courses ORDER BY week")]

    def set_course(self, week: int, folder: str, deadline: str) -> None:
        with self._db() as db:
            db.execute("UPDATE courses SET folder = ?, deadline = ? WHERE week = ?", (folder, deadline, week))

    def add_handin(self, entry_id: int, week: int, folder: str, late: bool, found: list, files: dict) -> None:
        blob = zlib.compress(json.dumps(files).encode())
        with self._db() as db:
            db.execute(
                "INSERT INTO handins (entry_id, week, folder, late, labs, files, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (entry_id, week, folder, late, json.dumps(found), blob, _now()),
            )

    def handins(self, entry_id: int | None = None) -> dict[int, dict[int, dict]]:
        """The latest hand-in of each week, without the files: {entry id: {week: hand-in}}."""
        where, args = ("WHERE entry_id = ?", (entry_id,)) if entry_id is not None else ("", ())
        latest: dict[int, dict[int, dict]] = {}
        with self._db() as db:
            rows = db.execute(
                f"SELECT id, entry_id, week, folder, late, labs, created_at FROM handins {where} ORDER BY id",
                args,
            ).fetchall()
        for r in rows:
            latest.setdefault(r["entry_id"], {})[r["week"]] = dict(r) | {"labs": json.loads(r["labs"])}
        return latest

    def handin_files(self, handin_id: int) -> dict[str, str]:
        with self._db() as db:
            row = db.execute("SELECT files FROM handins WHERE id = ?", (handin_id,)).fetchone()
        return json.loads(zlib.decompress(row["files"]))

    # The plain notebooks of each course, to compare with

    def set_original(self, week: int, folder: str, files: dict) -> None:
        with self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO originals VALUES (?, ?, ?, ?)",
                (week, folder, zlib.compress(json.dumps(files).encode()), _now()),
            )

    def originals(self) -> dict[int, dict]:
        with self._db() as db:
            rows = db.execute("SELECT week, folder, created_at FROM originals").fetchall()
        return {r["week"]: dict(r) for r in rows}

    def original_files(self, week: int) -> dict[str, str]:
        with self._db() as db:
            row = db.execute("SELECT files FROM originals WHERE week = ?", (week,)).fetchone()
        return json.loads(zlib.decompress(row["files"]))

    # The repository a student made in the Git lab, as owner/name

    def set_repo(self, entry_id: int, week: int, repo: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO repos VALUES (?, ?, ?)", (entry_id, week, repo))

    def repos(self, entry_id: int) -> dict[int, str]:
        with self._db() as db:
            rows = db.execute("SELECT week, repo FROM repos WHERE entry_id = ?", (entry_id,)).fetchall()
        return {r["week"]: r["repo"] for r in rows}

    def mark_dropped(self, catalogs: list[str]) -> None:
        with self._db() as db:
            db.executemany("UPDATE checks SET dropped = 1 WHERE catalog = ?", [(c,) for c in catalogs])

    # Checks: running, done or failed. Failed ones don't count towards the limit.

    def add_check(self, entry_id: int, handin_id: int, week: int) -> int:
        catalog = f"de2_verify_{secrets.token_hex(6)}"
        with self._db() as db:
            return db.execute(
                "INSERT INTO checks (entry_id, handin_id, week, status, stage, catalog, created_at)"
                " VALUES (?, ?, ?, 'running', 'Waiting to start', ?, ?)",
                (entry_id, handin_id, week, catalog, _now()),
            ).lastrowid

    def update_check(self, check_id: int, **values) -> None:
        if values.get("status") in ("done", "failed"):
            values["finished_at"] = _now()
        names = ", ".join(f"{name} = ?" for name in values)
        with self._db() as db:
            db.execute(f"UPDATE checks SET {names} WHERE id = ?", (*values.values(), check_id))

    def check(self, check_id: int) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM checks WHERE id = ?", (check_id,)).fetchone()
        return dict(row) if row else None

    def checks(self, entry_id: int | None = None) -> list[dict]:
        """Newest first, without the reports."""
        where, args = ("WHERE entry_id = ?", (entry_id,)) if entry_id is not None else ("", ())
        with self._db() as db:
            rows = db.execute(
                "SELECT id, entry_id, handin_id, week, status, stage, catalog, run_id, dropped, cost, created_at,"
                f" finished_at, json_extract(report, '$.totals') AS totals FROM checks {where} ORDER BY id DESC",
                args,
            ).fetchall()
        return [dict(r) | {"totals": json.loads(r["totals"]) if r["totals"] else None} for r in rows]

    def delete(self, entry_id: int) -> None:
        with self._db() as db:
            db.execute("DELETE FROM checks WHERE entry_id = ?", (entry_id,))
            db.execute("DELETE FROM repos WHERE entry_id = ?", (entry_id,))
            db.execute("DELETE FROM handins WHERE entry_id = ?", (entry_id,))
            db.execute("DELETE FROM entries WHERE id = ?", (entry_id,))

    def delete_all(self) -> None:
        with self._db() as db:
            db.execute("DELETE FROM checks")
            db.execute("DELETE FROM repos")
            db.execute("DELETE FROM handins")
            db.execute("DELETE FROM entries")
