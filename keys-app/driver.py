# Databricks notebook source
# /// script
# [tool.databricks.environment]
# environment_version = "5"
# ///
"""Runs in the student's workspace: executes a copy of their labs cell by cell and returns what happened.

Everything is written to a catalog made for this check, which is dropped at the end. Labs that only look at
tables from a job or pipeline the student built by hand read the student's own tables, and can't change them.
"""

import ast
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import traceback

READING = {"SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "LIST", "VALUES", "EXPLAIN", "FROM", "TABLE"}
WRITING = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|DROP|ALTER|COPY|TRUNCATE|REPLACE\s+TABLE)\b", re.IGNORECASE
)
QUOTED = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`[^`]*`|--[^\n]*|/\*.*?\*/""", re.DOTALL)
TOKEN = re.compile(QUOTED.pattern + "|.", re.DOTALL)
MAX_OUTPUT = 1500


def statements(sql):
    """Split on semicolons that aren't in strings, comments or a BEGIN ... END script."""
    if re.match(r"(\s|--[^\n]*\n|/\*.*?\*/)*BEGIN\b", sql, re.DOTALL | re.IGNORECASE):
        return [sql.strip().removesuffix(";")]
    parts, current = [], ""
    for token in TOKEN.findall(sql):
        if token == ";":
            parts.append(current)
            current = ""
        else:
            current += token
    return [
        p.strip()
        for p in [*parts, current]
        if QUOTED.sub(lambda m: "" if m[0][:2] in ("--", "/*") else m[0], p).strip()
    ]


def only_reads(sql):
    bare = QUOTED.sub(" ", sql)
    word = re.search(r"[A-Za-z]+", bare)
    return (
        bool(word)
        and word[0].upper() in READING
        and not (word[0].upper() in ("WITH", "EXPLAIN", "FROM") and WRITING.search(bare))
    )


class ReadOnly(Exception):
    pass


class ReadOnlySpark:
    """What the original's own Python cells get while they look at the student's tables."""

    def __init__(self, spark):
        self._spark = spark

    def sql(self, query, *args, **kwargs):
        if not all(only_reads(s) for s in statements(query)):
            raise ReadOnly(
                "Not run, because this lab is checked against your own tables and they must not change."
            )
        return self._spark.sql(query, *args, **kwargs)


def table_text(frame, rows=10):
    """A result as text: the column names and the first rows."""
    found = frame.limit(rows + 1).collect()
    lines = [" | ".join(frame.columns)]
    lines += [" | ".join(str(v)[:80] for v in row) for row in found[:rows]]
    return "\n".join(lines + (["..."] if len(found) > rows else []))


def short_error(error):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(error))  # terminal colours
    text = text.split("JVM stacktrace:")[0].strip() or type(error).__name__
    name = type(error).__name__
    return (text if text.startswith("[") else f"{name}: {text}")[:900]


class Check:
    def __init__(self, plan, spark, dbutils, folder, shell=None):
        self.plan, self.spark, self.dbutils, self.folder, self.shell = plan, spark, dbutils, folder, shell
        self.catalog = plan["catalog"]
        self.real = None
        self.deadline = time.time() + plan["seconds"]
        self.results, self.facts = [], {}

    # One cell

    @staticmethod
    def shown(value, *_, **__):
        if hasattr(value, "limit") and hasattr(value, "columns"):
            print(table_text(value))
        elif value is not None:
            print(str(value)[:MAX_OUTPUT])

    def sql(self, code, space):
        for statement in statements(code):
            frame = self.spark.sql(statement)
            if frame is not None and getattr(frame, "columns", None):
                space["_sqldf"] = frame
                print(table_text(frame))

    def python(self, code, space):
        lines = []
        for line in code.splitlines():
            command = re.match(r"\s*[%!]\s*(.+)", line)
            if not command or line.lstrip().startswith("%="):
                lines.append(line)
            elif command[1].startswith("pip "):
                done = subprocess.run(
                    [sys.executable, "-m", *command[1].split()], capture_output=True, text=True, check=False
                )
                if done.returncode:
                    raise RuntimeError(done.stderr[-500:])
            elif self.shell and line.lstrip().startswith("%"):
                name, _, rest = command[1].partition(" ")
                self.shell.run_line_magic(name, rest)
        tree = ast.parse("\n".join(lines))
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        exec(compile(tree, "<cell>", "exec"), space)  # noqa: S102
        if last:
            self.shown(eval(compile(ast.Expression(last.value), "<cell>", "eval"), space))

    def in_this_catalog(self, code):
        """Point the setup, and any catalog name the student typed out, to the catalog made for this check."""
        code = re.sub(r"catalog_forced\s*=\s*None", f"catalog_forced = '{self.catalog}'", code)
        return re.sub(re.escape(self.real), self.catalog, code, flags=re.IGNORECASE) if self.real else code

    def run(self, cell, space, own=False):
        out, started, error = io.StringIO(), time.time(), None
        code = cell["code"] if own else self.in_this_catalog(cell["code"])
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                if own and cell["kind"] == "sql" and not all(only_reads(s) for s in statements(code)):
                    raise ReadOnly(
                        "Not run, because this lab is checked against your own tables and they must not change."
                    )
                if own and cell["kind"] == "python" and not cell.get("original"):
                    raise ReadOnly("Not run, because this lab is checked against your own tables.")
                (self.sql if cell["kind"] == "sql" else self.python)(code, space)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            error = e
        status = "not run" if isinstance(error, ReadOnly) else "failed" if error else "worked"
        output = out.getvalue()
        return {
            "status": status,
            "error": short_error(error) if error else "",
            "output": output if len(output) <= MAX_OUTPUT else output[:MAX_OUTPUT] + "...",
            "ms": round((time.time() - started) * 1000),
        }

    # One lab

    def new_space(self, reader=None):
        space = {"__name__": "__main__", "spark": reader or self.spark, "dbutils": self.dbutils}
        return space | {"display": self.shown, "displayHTML": lambda *_: None}

    def lab(self, lab):
        os.chdir(os.path.join(self.folder, lab["folder"]))
        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        self.spark.sql(f"USE CATALOG {self.catalog}")
        space, results, broken = self.new_space(), {}, ""
        self.real = lab["real_prefix"] and f"{lab['real_prefix']}_{self.user}"
        own = False
        for number, cell in enumerate(lab["cells"]):
            result = None
            if cell["kind"] in ("text", "other") or cell.get("blank"):
                result = {"status": "not run", "error": "", "output": "", "ms": 0}
            elif time.time() > self.deadline:
                result = {"status": "not run", "error": "The check ran out of time.", "output": "", "ms": 0}
            elif broken:
                result = {"status": "not run", "error": broken, "output": "", "ms": 0}
            elif cell["kind"] == "run":
                for part in cell["setup"]:
                    result = self.run(part, space)
                    if result["status"] != "worked":
                        broken = "The setup at the top of this lab failed, so the rest could not run."
                        break
                if not broken and lab["own_tables"] and not own:
                    own = self.use_own_tables(space)
            else:
                result = self.run(cell, space, own)
            results[number] = result
        return {"name": lab["name"], "own_tables": own, "cells": results}

    def use_own_tables(self, space):
        """Switch to the tables the student made during the course. Every cell after this can only read."""
        schema = self.spark.sql("SELECT current_schema()").first()[0]
        try:
            self.spark.sql(f"USE CATALOG {self.real}")
            self.spark.sql(f"USE SCHEMA {schema}")
        except Exception:  # noqa: BLE001
            self.spark.sql(f"USE CATALOG {self.catalog}")
            self.spark.sql(f"USE SCHEMA {schema}")
            return False
        with contextlib.suppress(Exception):
            self.spark.sql(f"SET VAR my_catalog = '{self.real}'")
        space |= {"my_catalog": self.real, "spark": ReadOnlySpark(self.spark)}
        return True

    # Pipelines the student built

    def look(self, lab):
        """Answer our own questions about the student's tables. None if a table isn't there."""
        facts = {}
        for key, query in lab["queries"].items():
            query = query.replace("{catalog}", f"{lab['real_prefix']}_{self.user}")
            facts[key] = None
            if only_reads(query):
                with contextlib.suppress(Exception):
                    rows = self.spark.sql(query).limit(100).collect()
                    facts[key] = [[None if v is None else str(v) for v in row] for row in rows]
        return facts

    # Everything

    def drop(self, name):
        """Only catalogs that a check made: de2_verify_ and 12 random characters."""
        if not re.fullmatch(r"de2_verify_[0-9a-f]{12}", name):
            return
        for row in self.spark.sql("SHOW CATALOGS").collect():
            if row[0] == name or row[0].startswith(name + "_"):
                self.spark.sql(f"DROP CATALOG IF EXISTS {row[0]} CASCADE")

    def all(self):
        problem, dropped = "", []
        try:
            for name in self.plan["leftovers"]:
                with contextlib.suppress(Exception):
                    self.drop(name)
                    dropped.append(name)
            email = self.spark.sql("SELECT current_user()").first()[0]
            safe = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", email.split("@")[0].strip().lower())).strip(
                "_"
            )
            self.user = (safe or "user")[:19]
            self.spark.sql(f"CREATE CATALOG {self.catalog}")
            with contextlib.suppress(Exception):  # frame.display() would not be captured otherwise
                type(self.spark.range(1)).display = self.shown
            for lab in self.plan["labs"]:
                self.results.append(self.lab(lab))
            for lab in self.plan["built"]:
                self.facts[lab["name"]] = self.look(lab)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            problem = short_error(e)
        finally:
            os.chdir(self.folder)
            with contextlib.suppress(Exception):
                self.drop(self.catalog)
                dropped.append(self.catalog)
        return {"labs": self.results, "facts": self.facts, "problem": problem, "dropped": dropped}


if "dbutils" in globals():
    here = os.getcwd()
    with open(os.path.join(here, "plan.json")) as f:
        the_plan = json.load(f)
    with contextlib.suppress(Exception):
        from IPython import get_ipython

        the_shell = get_ipython()
    answer = Check(the_plan, spark, dbutils, here, globals().get("the_shell")).all()  # noqa: F821
    dbutils.notebook.exit(json.dumps(answer))  # noqa: F821
