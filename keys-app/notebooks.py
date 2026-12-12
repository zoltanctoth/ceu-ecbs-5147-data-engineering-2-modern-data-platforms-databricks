"""Reading Databricks notebook source: cells, placeholders, and matching a student's cells to the original's."""

import re
from difflib import SequenceMatcher

BLANK = re.compile(r"<\s*FILL[-_ ]?IN\s*>", re.IGNORECASE)
TODO = re.compile(r"(#|--).*\bTODO\b")
SEPARATOR = re.compile(r"^(?:#|--|//) COMMAND -+[ \t]*$", re.MULTILINE)
NOTEBOOK = re.compile(r"(#|--|//) Databricks notebook source")
PREFIX = re.compile(r"^(?:#|--|//) (?:Databricks notebook source.*|DBTITLE.*|MAGIC ?)", re.MULTILINE)
MAGIC = re.compile(r"%([a-z_-]+)[ \t]*")
KINDS = {"md": "text", "md-sandbox": "text", "sql": "sql", "python": "python", "run": "run"}


def cells(source: str, language: str) -> list[dict]:
    """Split into {kind, code}. Kinds: text, sql, python, run, or other for magics we can't run."""
    found = []
    for raw in SEPARATOR.split(source):
        code = PREFIX.sub("", raw).strip()
        kind, magic = language, MAGIC.match(code)
        if magic and not (language == "python" and magic[1] not in {*KINDS, "sh", "fs", "r", "scala"}):
            kind = KINDS.get(magic[1], "other")
            code = code[magic.end() :].strip()
        if code:
            found.append({"kind": kind, "code": code})
    return found


def without_comments(cell: dict) -> str:
    mark = r"--" if cell["kind"] == "sql" else r"#"
    return re.sub(rf"{mark}[^\n]*", "", cell["code"])


def is_blank(cell: dict) -> bool:
    """True if a placeholder is left in the code. One that is only mentioned in a comment doesn't count."""
    return cell["kind"] in ("sql", "python") and bool(BLANK.search(without_comments(cell)))


def is_task(cell: dict) -> bool:
    return is_blank(cell) or (cell["kind"] in ("sql", "python") and bool(TODO.search(cell["code"])))


def plain_text(cell: dict) -> str:
    """Instructions without their HTML, to keep the review short."""
    if cell["kind"] != "text":
        return cell["code"]
    import html

    text = re.sub(r"<(script|style)\b.*?</\1>", "", cell["code"], flags=re.DOTALL)
    text = html.unescape(re.sub(r"</?(?!FILL)[a-zA-Z][^<>]*>", "", text))
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def match(original: list[dict], student: list[dict]) -> dict[int, list[int]]:
    """For each original cell, the student's cells that stand in its place. Empty if they removed it."""
    a, b = ([(c["kind"], c["code"]) for c in side] for side in (original, student))
    where: dict[int, list[int]] = {}
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal" or i2 - i1 == j2 - j1:
            where |= {i: [j1 + i - i1] for i in range(i1, i2)}
        else:
            where |= {i: list(range(j1, j2)) for i in range(i1, i2)}
    return where
