"""Bring the DB in line with config: migrations, company, departments, core agents."""
from __future__ import annotations

import sqlite3

from .config import Config
from .db import connect, migrate, set_setting


def sync_config(conn: sqlite3.Connection, cfg: Config) -> int:
    """Upsert company, departments and their lead agents. Returns company id."""
    name = cfg.company["name"]
    conn.execute("INSERT INTO companies(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (name,))
    company_id = conn.execute("SELECT id FROM companies WHERE name=?", (name,)).fetchone()["id"]

    ceo = cfg.company.get("ceo") or {}
    depts = [("ceo", "CEO Office", None)] + [(d.key, d.name, d.report_cron) for d in cfg.departments]
    personas = {"ceo": (ceo.get("name", "CEO"), ceo.get("personality", ""))}
    personas.update({d.key: (d.lead.name, d.lead.personality) for d in cfg.departments if d.lead})
    for key, dname, cron in depts:
        conn.execute(
            "INSERT INTO departments(company_id, key, name, report_cron) VALUES (?,?,?,?) "
            "ON CONFLICT(company_id, key) DO UPDATE SET name=excluded.name, report_cron=excluded.report_cron",
            (company_id, key, dname, cron),
        )
        dept_id = conn.execute(
            "SELECT id FROM departments WHERE company_id=? AND key=?", (company_id, key)
        ).fetchone()["id"]
        role = "ceo" if key == "ceo" else "lead"
        title = "CEO" if role == "ceo" else f"{dname} Lead"
        name, personality = personas.get(key, (title, ""))
        exists = conn.execute("SELECT id FROM agents WHERE department_id=? AND role=?", (dept_id, role)).fetchone()
        if exists:
            conn.execute("UPDATE agents SET name=?, title=?, personality=? WHERE id=?",
                         (name, title, personality, exists["id"]))
        else:
            conn.execute("INSERT INTO agents(department_id, role, name, title, personality) VALUES (?,?,?,?,?)",
                         (dept_id, role, name, title, personality))

    for r in cfg.roles:
        dept_id = conn.execute("SELECT id FROM departments WHERE company_id=? AND key=?",
                               (company_id, r.department)).fetchone()["id"]
        conn.execute(
            "INSERT INTO agents(department_id, role, name, title, personality, role_key) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(role_key) WHERE role_key IS NOT NULL DO UPDATE SET name=excluded.name, title=excluded.title, "
            "personality=excluded.personality, department_id=excluded.department_id",
            (dept_id, "worker", r.name, r.title, r.personality, r.key),
        )
    set_setting(conn, "mode", cfg.mode)
    return company_id


def open_db(cfg: Config) -> sqlite3.Connection:
    conn = connect(cfg.db_path)
    migrate(conn)
    sync_config(conn, cfg)
    return conn
