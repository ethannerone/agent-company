"""The Shop room's dashboard: designs waiting for the owner, and approved designs with where they are
(Printify upload/draft, live on Etsy) and how they're doing (price, cost, views, favorites). Plain reads."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

from .agents import lead
from .config import Config
from .db import utcnow
from .tools import design


def _design(r, flags: dict) -> dict:
    inp, out = json.loads(r["input_json"]), json.loads(r["output_json"] or "{}")
    return {"task_id": r["id"], "text": inp.get("text", ""), "product": inp.get("product", ""),
            "background": design.background(out.get("svg", "")) if out.get("svg") else None,
            "png": f"/api/designs/{r['id']}.png", "flag": flags.get(r["id"]),
            "mug_colors": inp.get("mug_colors", [])}


def _etsy(conn, cfg: Config) -> list[dict]:
    """Latest snapshot of each live listing, with its 7-day change."""
    day = conn.execute("SELECT MAX(day) d FROM shop_listing_daily").fetchone()["d"]
    if not day:
        return []
    week_ago = (utcnow().astimezone(cfg.tz).date() - timedelta(days=7)).isoformat()
    out = []
    for r in conn.execute("SELECT * FROM shop_listing_daily WHERE day=?", (day,)):
        old = conn.execute("SELECT views, favorites FROM shop_listing_daily WHERE listing_id=? AND day>=? ORDER BY day "
                           "LIMIT 1", (r["listing_id"], week_ago)).fetchone()
        out.append({"listing_id": r["listing_id"], "title": r["title"], "price": r["price"], "cost": r["cost"],
                    "views": r["views"] or 0, "favorites": r["favorites"] or 0,
                    "views_7d": (r["views"] or 0) - ((old["views"] or 0) if old else 0),
                    "favorites_7d": (r["favorites"] or 0) - ((old["favorites"] or 0) if old else 0),
                    "url": f"https://www.etsy.com/listing/{r['listing_id']}", "as_of": day})
    return out


def dashboard(conn: sqlite3.Connection, cfg: Config) -> dict:
    flags = {r["task_id"]: r["status"] for r in conn.execute("SELECT * FROM design_flags")}
    uploads = {r["task_id"]: r for r in conn.execute("SELECT * FROM printify_uploads")}
    listings = _etsy(conn, cfg)
    pending, approved = [], []
    for d in conn.execute("SELECT * FROM decisions WHERE kind='design_review' ORDER BY id DESC"):
        mid = json.loads(d["payload_json"] or "{}").get("mission_id")
        if d["status"] == "open":
            for r in lead.accepted_designs(conn, mid):
                pending.append({**_design(r, flags), "decision_id": d["id"]})
            continue
        for r in lead.approved_designs(conn, d):
            item = {**_design(r, flags), "decision_id": d["id"]}
            up = uploads.get(r["id"])
            item["printify"] = ("draft product" if up and up["product_id"] else "in media library"
                                if up and up["upload_id"] else ("upload failed" if up and up["error"] else "not uploaded"))
            key = " ".join(design.words(item["text"]))
            item["etsy"] = next((x for x in listings if key and key in " ".join(design.words(x["title"]))), None)
            approved.append(item)
    return {"pending": pending, "approved": approved, "listings": listings}
