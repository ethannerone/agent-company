"""The office API + static UI. Plain code: no model calls happen here.

Run:  python -m agentco.api [--config config.yaml]
Then open http://<this-mac>.local:8000/ on any device on the home network.

Writes are limited to what the owner does: answer a decision, tick off a to-do, send evidence
for a to-do (notes + screenshots, saved to the vault), flip the kill switch. If UI_TOKEN is set in .env, every request needs it (open /?token=... once and
the browser keeps a cookie).
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import budget, decisions, vault
from ..bootstrap import open_db
from ..config import Config, load
from ..db import connect
from . import state

log = logging.getLogger("agentco.api")
WEB = Path(__file__).resolve().parents[2] / "web"
COOKIE = "agentco_token"


class FreshStatic(StaticFiles):
    """UI files are always revalidated (cheap 304s), so a browser never runs stale JS after an update."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


class AnswerIn(BaseModel):
    text: str


class EvidenceIn(BaseModel):
    text: str = ""
    images: list[str] = []   # data URLs (data:image/png;base64,...) from the browser


def _data_url(u: str) -> tuple[str, bytes]:
    import base64
    import binascii
    head, _, b64 = u.partition(",")
    if not head.startswith("data:") or ";base64" not in head:
        raise HTTPException(400, "screenshots must be sent as base64 data URLs")
    try:
        return head[5:].split(";")[0], base64.b64decode(b64, validate=True)
    except binascii.Error:
        raise HTTPException(400, "a screenshot could not be decoded")


class KillIn(BaseModel):
    on: bool


def create_app(cfg: Config) -> FastAPI:
    boot = open_db(cfg)  # migrations + config sync, once
    boot.close()
    vault.ensure(cfg)
    app = FastAPI(title="Agent Company office", docs_url=None, redoc_url=None)

    def db():
        return connect(cfg.db_path)

    def read(fn, *a):
        conn = db()
        try:
            return fn(conn, *a)
        finally:
            conn.close()

    # ---- auth (optional) ----------------------------------------------------------------

    @app.middleware("http")
    async def token_gate(request: Request, call_next):
        token = os.environ.get("UI_TOKEN", "").strip()
        if not token:
            return await call_next(request)
        given = (request.query_params.get("token") or request.headers.get("x-token")
                 or request.cookies.get(COOKIE) or "")
        if not hmac.compare_digest(given.encode(), token.encode()):
            return JSONResponse({"detail": "token required: open /?token=<UI_TOKEN>"}, status_code=401)
        if request.query_params.get("token") and request.url.path == "/":
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=3600 * 24 * 365)
            return resp
        return await call_next(request)

    # ---- reads ----------------------------------------------------------------------------

    @app.get("/api/state")
    def get_state():
        return read(state.snapshot, cfg)

    @app.get("/api/rooms/{key}")
    def get_room(key: str):
        r = read(state.room, cfg, key)
        if r is None:
            raise HTTPException(404, f"no room {key!r}")
        return r

    @app.get("/api/reports/{report_id}")
    def get_report(report_id: int):
        conn = db()
        try:
            r = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        finally:
            conn.close()
        if r is None or not r["vault_path"]:
            raise HTTPException(404, "no such report")
        try:
            fm, body = vault.read(cfg, r["vault_path"])
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "report note is missing from the vault")
        return {"id": r["id"], "kind": r["kind"], "period": r["period"], "path": r["vault_path"],
                "frontmatter": fm, "body": body}

    @app.get("/api/designs/{task_id}.png")
    def design_png(task_id: int):
        """A design's rendered PNG from the vault (only design_file outputs under 08 Designs)."""
        conn = db()
        try:
            r = conn.execute("SELECT output_json FROM tasks WHERE id=? AND type='design_file'", (task_id,)).fetchone()
        finally:
            conn.close()
        rel = (json.loads(r["output_json"] or "{}").get("png_path", "") if r else "")
        if not rel.startswith("08 Designs/") or ".." in rel:
            raise HTTPException(404, "no such design")
        path = vault._abs(cfg, rel)
        if not path.is_file():
            raise HTTPException(404, "design file is missing from the vault")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/decisions")
    def get_decisions(status: str = "open"):
        def q(conn):
            rows = decisions.open_rows(conn) if status == "open" else \
                conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 100").fetchall()
            return [state._decision(r) for r in rows]
        return read(q)

    @app.get("/api/budget")
    def get_budget():
        return read(budget.summary, cfg)

    @app.get("/api/mode")
    def get_mode():
        return {"mode": cfg.mode}

    # ---- owner actions ------------------------------------------------------------------

    @app.post("/api/decisions/{decision_id}/answer")
    def answer(decision_id: int, body: AnswerIn):
        if not body.text.strip():
            raise HTTPException(400, "answer is empty")
        ok = read(lambda conn: decisions.answer(conn, cfg, decision_id, body.text, via="ui"))
        if not ok:
            raise HTTPException(409, "decision is not open")
        return {"ok": True}

    @app.post("/api/todos/{todo_id}/done")
    def todo_done(todo_id: int):
        if not read(decisions.finish_todo, todo_id):
            raise HTTPException(409, "to-do is not open")
        return {"ok": True}

    @app.post("/api/todos/{todo_id}/evidence")
    def todo_evidence(todo_id: int, body: EvidenceIn):
        images = [_data_url(u) for u in body.images]
        try:
            eid = read(lambda conn: decisions.add_evidence(conn, cfg, todo_id, body.text, images, via="ui"))
        except decisions.EvidenceError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "evidence_id": eid}

    @app.post("/api/kill")
    def kill(body: KillIn):
        read(budget.set_kill_switch, body.on)
        if not body.on:
            read(decisions.resume_parked)
        log.warning("kill switch turned %s from the office UI", "ON" if body.on else "off")
        return {"kill_switch": body.on}

    # ---- live stream (SSE) ------------------------------------------------------------------

    @app.get("/api/stream")
    async def stream(request: Request, limit: int = 0):
        """Sends `event: state` with a full snapshot now and whenever the DB changes."""
        async def gen():
            last, sent, quiet = None, 0, 0.0
            while not await request.is_disconnected():
                fp = await asyncio.to_thread(read, state.fingerprint)
                if fp != last:
                    snap = await asyncio.to_thread(read, state.snapshot, cfg)
                    yield f"event: state\ndata: {json.dumps(snap, default=str)}\n\n"
                    last, quiet = fp, 0.0
                    sent += 1
                    if limit and sent >= limit:
                        return
                elif quiet >= 15:
                    yield ": keepalive\n\n"
                    quiet = 0.0
                await asyncio.sleep(cfg.api.poll_seconds)
                quiet += cfg.api.poll_seconds
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- static UI ----------------------------------------------------------------------

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/web", FreshStatic(directory=WEB), name="web")
    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="Agent Company office UI + API")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load(args.config)
    uvicorn.run(create_app(cfg), host=args.host or cfg.api.host, port=args.port or cfg.api.port, log_level="info")
