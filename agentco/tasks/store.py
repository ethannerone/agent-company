"""Task rows: create, read, update. Missions are tasks of type 'mission' owned by a lead."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from ..db import iso, utcnow

OPEN = ("pending", "running", "escalated")


@dataclass
class Task:
    id: int
    department_id: int
    parent_id: int | None
    type: str
    input: dict
    output: dict | None
    tier: str | None
    status: str
    attempts: int
    progress_note: str | None
    agent_id: int | None = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Task":
        return cls(r["id"], r["department_id"], r["parent_id"], r["type"], json.loads(r["input_json"]),
                   json.loads(r["output_json"]) if r["output_json"] else None, r["tier"], r["status"],
                   r["attempts"], r["progress_note"], r["agent_id"])


def dept_id(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute("SELECT id FROM departments WHERE key=?", (key,)).fetchone()
    if not row:
        raise KeyError(f"unknown department {key!r}")
    return row["id"]


def dept_key(conn: sqlite3.Connection, department_id: int) -> str:
    return conn.execute("SELECT key FROM departments WHERE id=?", (department_id,)).fetchone()["key"]


def create(conn: sqlite3.Connection, department_id: int, type: str, input: dict, parent_id: int | None = None,
           tier: str | None = None, agent_id: int | None = None) -> int:
    return conn.execute(
        "INSERT INTO tasks(department_id, parent_id, type, input_json, tier, agent_id) VALUES (?,?,?,?,?,?)",
        (department_id, parent_id, type, json.dumps(input, sort_keys=True), tier, agent_id),
    ).lastrowid


def role_agent_id(conn: sqlite3.Connection, role_key: str) -> int | None:
    if role_key == "__none__":
        return None
    row = conn.execute("SELECT id FROM agents WHERE role_key=?", (role_key,)).fetchone()
    return row["id"] if row else None


def get(conn: sqlite3.Connection, task_id: int) -> Task:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"no task {task_id}")
    return Task.from_row(row)


def update(conn: sqlite3.Connection, task_id: int, **fields) -> None:
    if "output" in fields:
        fields["output_json"] = json.dumps(fields.pop("output"))
    fields["updated_at"] = iso(utcnow())
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))


def children(conn: sqlite3.Connection, parent_id: int) -> list[Task]:
    return [Task.from_row(r) for r in conn.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY id", (parent_id,))]


def exists_sibling(conn: sqlite3.Connection, parent_id: int, type: str, input: dict) -> bool:
    return conn.execute(
        "SELECT 1 FROM tasks WHERE parent_id=? AND type=? AND input_json=?",
        (parent_id, type, json.dumps(input, sort_keys=True)),
    ).fetchone() is not None


def record_attempt(conn: sqlite3.Connection, task_id: int, tier: str, model: str, ok: bool,
                   failure_reason: str | None, cost_micro: int) -> None:
    conn.execute(
        "INSERT INTO task_attempts(task_id, tier, model, ok, failure_reason, cost_micro) VALUES (?,?,?,?,?,?)",
        (task_id, tier, model, int(ok), failure_reason, cost_micro),
    )
