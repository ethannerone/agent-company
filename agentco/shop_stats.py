"""Our own Etsy shop, once a day: sales, reviews and each listing's price, views and favorites.

Public data through Etsy's official API (the same read-only key as `etsy_search`), so it's free and
within what the owner's app is approved for. Taken when the morning brief runs; shown in the brief
and in the CEO's context, with the owner's pricing plan checked in code.
"""
from __future__ import annotations

import html
import logging
import sqlite3
from datetime import timedelta

from .config import Config
from .db import utcnow

log = logging.getLogger("agentco.shop")


def _today(cfg: Config) -> str:
    return utcnow().astimezone(cfg.tz).date().isoformat()


def snapshot(conn: sqlite3.Connection, cfg: Config, client=None, printify_client=None) -> bool:
    """Store today's numbers. False if no shop is configured or Etsy isn't set up."""
    from .tools import etsy
    sid = cfg.shop.etsy_shop_id
    if not sid or (client is None and not etsy.configured()):
        return False
    client = client or etsy.EtsyClient()
    day = _today(cfg)
    s = client._get(f"/shops/{sid}")
    conn.execute("INSERT OR REPLACE INTO shop_daily(day, sales, reviews, rating, active, shop_name) VALUES (?,?,?,?,?,?)",
                 (day, s.get("transaction_sold_count"), s.get("review_count"), s.get("review_average"),
                  s.get("listing_active_count"), s.get("shop_name")))
    for x in client._get(f"/shops/{sid}/listings/active", {"limit": 100}).get("results", []):
        p = x.get("price") or {}
        price = p["amount"] / p["divisor"] if p.get("amount") is not None and p.get("divisor") else None
        conn.execute("INSERT OR REPLACE INTO shop_listing_daily(day, listing_id, title, price, currency, views, "
                     "favorites) VALUES (?,?,?,?,?,?,?)", (day, x["listing_id"], html.unescape(x.get("title", "")), price,
                                                           p.get("currency_code"), x.get("views"), x.get("num_favorers")))
    try:
        from .tools import printify
        pf = printify_client if printify_client is not None else (printify.PrintifyClient() if printify.configured() else None)
        if pf is not None:
            for lid, cost in printify.costs_by_etsy_listing(pf).items():
                conn.execute("UPDATE shop_listing_daily SET cost=? WHERE day=? AND listing_id=?", (cost, day, lid))
    except Exception:
        log.exception("printify costs failed")   # costs are a bonus; the Etsy snapshot still counts
    return True


def pricing_check(cfg: Config, sales: int | None, reviews: int | None) -> str:
    """The owner's plan (2026-12-01): open about 10-15% under comparable mugs, raise once there's a track record."""
    sales, reviews = sales or 0, reviews or 0
    after_s, after_r = cfg.shop.raise_prices_after_sales, cfg.shop.raise_prices_after_reviews
    if not after_s and not after_r:   # owner 2026-12-05: the raise plan is dropped
        return "Prices are fixed by the owner (white mugs $14.99, coloured mugs $16.99); don't propose raises."
    if sales >= after_s or reviews >= after_r:
        return (f"Time to consider raising prices toward comparable listings (about $21-23 for mugs): the shop has "
                f"{sales} sales and {reviews} reviews (plan: raise after {after_s} sales or {after_r} reviews).")
    return (f"Keep intro prices for now: {sales} sales and {reviews} reviews so far "
            f"(plan: raise after {after_s} sales or {after_r} reviews).")


def summary(conn: sqlite3.Connection, cfg: Config) -> str:
    """Latest snapshot with change over the last 7 days, or '' if there is none."""
    row = conn.execute("SELECT * FROM shop_daily ORDER BY day DESC LIMIT 1").fetchone()
    if row is None:
        return ""
    week_ago = (utcnow().astimezone(cfg.tz).date() - timedelta(days=7)).isoformat()
    name = f"Shop name on Etsy: {row['shop_name']}. " if row["shop_name"] else ""
    lines = [f"{name}As of {row['day']}: {row['active'] or 0} active listings, {row['sales'] or 0} sales, "
             f"{row['reviews'] or 0} reviews" + (f" (avg {row['rating']:.1f})" if row["rating"] else "") + "."]
    for r in conn.execute("SELECT * FROM shop_listing_daily WHERE day=? ORDER BY views DESC", (row["day"],)):
        old = conn.execute("SELECT views, favorites FROM shop_listing_daily WHERE listing_id=? AND day>=? "
                           "ORDER BY day LIMIT 1", (r["listing_id"], week_ago)).fetchone()
        dv = (r["views"] or 0) - (old["views"] or 0) if old else 0
        df = (r["favorites"] or 0) - (old["favorites"] or 0) if old else 0
        price = f"${r['price']:.2f}" if r["price"] is not None else "?"
        if r["cost"] is not None:
            price += f" (Printify cost ${r['cost']:.2f} + shipping)"
        lines.append(f"- [listing {r['listing_id']}] {r['title'][:70]}: {price}, {r['views'] or 0} views (+{dv} this week), "
                     f"{r['favorites'] or 0} favorites (+{df})")
    lines.append("Pricing: " + pricing_check(cfg, row["sales"], row["reviews"]))
    return "\n".join(lines)
