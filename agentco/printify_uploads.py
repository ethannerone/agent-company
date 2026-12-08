"""After the owner approves designs: upload each PNG to the owner's Printify media library, then make a
DRAFT product from it (with the accepted listing text) when there's a template for that product type.

Owner decision 2026-12-01: uploading design images is allowed; creating/publishing products and anything
to do with orders is not (the client has no such methods). Runs as its own event so a network problem
never blocks the owner's answer, and records each upload so a retry never uploads twice.
"""
from __future__ import annotations

import json
import logging
import re

from . import events, vault
from .agents import lead
from .tools import printify

log = logging.getLogger("agentco.printify")


def file_name(task_id: int, text: str) -> str:
    words = re.sub(r"[^\w' -]", "", text or "design").strip()[:60]
    return f"{task_id} {words}.png"


def on_printify_upload(ctx, ev: events.Event) -> None:
    conn, cfg = ctx.conn, ctx.cfg
    if not printify.configured() and "printify" not in (ctx.tools or {}):
        return
    from . import decisions
    row = decisions.get(conn, ev.payload["decision_id"])
    client = (ctx.tools or {}).get("printify") or printify.PrintifyClient()
    from .tools import design
    done, drafts, failed = 0, 0, []
    shop_id = None
    for r in lead.approved_designs(conn, row):
        rec = conn.execute("SELECT * FROM printify_uploads WHERE task_id=?", (r["id"],)).fetchone()
        out, inp = json.loads(r["output_json"] or "{}"), json.loads(r["input_json"])
        if inp.get("product") == "logo":
            continue   # the shop's own logo goes on Etsy, not into Printify
        name = file_name(r["id"], inp.get("text", ""))
        try:
            upload_id = rec["upload_id"] if rec and rec["upload_id"] else None
            if upload_id is None:
                upload_id = client.upload_image(name, vault._abs(cfg, out["png_path"]).read_bytes()).get("id")
                conn.execute("INSERT OR REPLACE INTO printify_uploads(task_id, decision_id, upload_id, file_name) "
                             "VALUES (?,?,?,?)", (r["id"], row["id"], upload_id, name))
                done += 1
            tpl = cfg.shop.printify_templates.get(inp.get("product", ""))
            if tpl and not (rec and rec["product_id"]):
                listing = lead.listing_for(conn, inp.get("text", ""), r["id"], inp.get("concept", ""))
                if listing is None:
                    continue   # no accepted listing text yet: the upload alone is still useful
                shop_id = shop_id or client.etsy_shop_id()
                body = printify.draft_body(tpl, listing["title"], listing["description"], listing["tags"], upload_id,
                                           design.background(out.get("svg", "")) or "#ffffff",
                                           inp.get("mug_colors"))
                pid = client.create_draft_product(shop_id, body).get("id")
                conn.execute("UPDATE printify_uploads SET product_id=?, error=NULL WHERE task_id=?", (pid, r["id"]))
                drafts += 1
        except (printify.PrintifyError, OSError, KeyError) as e:
            conn.execute("INSERT INTO printify_uploads(task_id, decision_id, file_name, error) VALUES (?,?,?,?) "
                         "ON CONFLICT(task_id) DO UPDATE SET error=excluded.error", (r["id"], row["id"], name, str(e)[:300]))
            failed.append(str(e))
    log.info("printify: decision %s uploaded %d, drafts %d, failed %d", row["id"], done, drafts, len(failed))
    notifier = (ctx.tools or {}).get("notify")
    if notifier is not None and (done or drafts or failed):
        msg = f"{done} design(s) uploaded to your Printify library, {drafts} draft product(s) ready to review." + \
            (f" {len(failed)} failed: {failed[0][:120]}" if failed else "")
        notifier.send("Printify", msg, tags="arrow_up")
