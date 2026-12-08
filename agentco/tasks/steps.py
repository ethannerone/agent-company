"""Plain-code steps for task types: web search runner and pre-model preparation."""
from __future__ import annotations

from .. import budget
from ..tools import sources
from ..tools.web import FetchError, SearchError
from . import store
from .catalog import CannotRun, EtsySearchIn, FetchIn, IpCheckIn, PrintifyUpdateIn, VerifyIn, WebSearchIn


def _mission_of(ctx, task_id: int) -> int | None:
    return store.get(ctx.conn, task_id).parent_id


def run_web_search(ctx, task_id: int, inp: WebSearchIn) -> dict:
    engine = ctx.tools["search"]
    n = ctx.cfg.research.results_per_query
    res = None
    if engine.paid:
        res = budget.gate(ctx.conn, ctx.cfg, line="search", kind="search", model=None,
                          estimate_micro=budget.search_cost_micro(ctx.cfg), task_id=task_id)
    try:
        hits = engine.search(inp.query, n)
    except SearchError as e:
        if res:
            budget.release(ctx.conn, res)
        raise CannotRun(str(e)) from e
    if res:
        budget.settle(ctx.conn, ctx.cfg, res, budget.search_cost_micro(ctx.cfg))
    return {"query": inp.query, "results": [{"title": h.title, "url": h.url, "snippet": h.snippet} for h in hits]}


MAX_SHOP_LOOKUPS = 8


def run_etsy_search(ctx, task_id: int, inp: EtsySearchIn) -> dict:
    """Etsy's official API (free, read-only). Each listing and the search itself are stored as sources,
    so findings can cite them and pass the citation check."""
    from urllib.parse import quote_plus

    from ..tools import etsy

    try:
        client = ctx.tools.get("etsy") or etsy.EtsyClient()
        listings, _ = client.search(inp.keywords, inp.limit, inp.sort_on)
        shops = {}
        for sid in list(dict.fromkeys(x.shop_id for x in listings if x.shop_id))[:MAX_SHOP_LOOKUPS]:
            shops[sid] = client.shop(sid)
        names = {}
        for n in inp.shop_names:
            found = client.shops_named(n)
            names[n] = {"taken": any(f.lower() == n.lower() for f in found),
                        "similar": [f for f in found if f.lower() != n.lower()][:8]}
    except etsy.EtsyError as e:
        raise CannotRun(str(e)) from e
    results = []
    for x in listings:
        sh = shops.get(x.shop_id, {})
        hit = {"title": x.title, "url": x.url, "price": x.price, "currency": x.currency, "favorites": x.favorites,
               "tags": x.tags, "shop_name": sh.get("shop_name", ""), "shop_sales": sh.get("sales"),
               "shop_reviews": sh.get("reviews")}
        results.append(hit)
        if x.url:
            text = (f"Etsy listing (via Etsy's official API): {x.title}\nPrice: {x.price} {x.currency}\n"
                    f"Favorites: {x.favorites}\nTags: {', '.join(x.tags)}\n"
                    f"Shop: {hit['shop_name'] or x.shop_id}; shop total sales: {hit['shop_sales']}; "
                    f"shop reviews: {hit['shop_reviews']}")
            sources.link(ctx.conn, task_id, sources.save(ctx.conn, x.url, f"Etsy listing: {x.title[:80]}", text))
    summary = etsy.summarize(listings)
    api_url = f"{etsy.BASE}/listings/active?keywords={quote_plus(inp.keywords)}"
    sources.link(ctx.conn, task_id, sources.save(
        ctx.conn, api_url, f"Etsy API search: {inp.keywords}",
        f"Etsy official API search for '{inp.keywords}' ({summary['listings']} active listings returned)\n"
        f"Median price: {summary['median_price']}; price range: {summary['price_range']}; "
        f"median favorites: {summary['median_favorites']}\nTop tags: {', '.join(summary['top_tags'])}"))
    for n, v in names.items():
        sources.link(ctx.conn, task_id, sources.save(
            ctx.conn, f"{etsy.BASE}/shops?shop_name={quote_plus(n)}", f"Etsy API shop-name lookup: {n}",
            f"Etsy official API shop lookup for '{n}': {'TAKEN' if v['taken'] else 'no shop with exactly this name'}; "
            f"similar shop names: {', '.join(v['similar']) or 'none'}"))
    return {"keywords": inp.keywords, "source_url": api_url, **summary, "results": results, "shop_names": names}


def prepare_fetch(ctx, task_id: int, inp: FetchIn) -> tuple[str, dict]:
    row = sources.get(ctx.conn, inp.url)
    if row is not None and row["text"]:
        sid, title, text = row["id"], row["title"], row["text"]
    else:
        try:
            page = ctx.tools["fetch"].fetch(inp.url)
        except FetchError as e:
            raise CannotRun(f"couldn't fetch {inp.url}: {e}") from e
        sid = sources.save(ctx.conn, inp.url, page.title, page.text, page.final_url)
        title, text = page.title, page.text
    sources.link(ctx.conn, task_id, sid)
    shown = text[: ctx.cfg.research.page_chars_to_model]
    extra = f"Page URL: {inp.url}\nPage title: {title}\n\nPage text:\n<<<\n{shown}\n>>>"
    return extra, {"page": {"url": inp.url, "title": title, "text": text}}


def prepare_verify(ctx, task_id: int, inp: VerifyIn) -> tuple[str, dict]:
    fetched = sources.known_sources(ctx.conn, _mission_of(ctx, task_id))
    per_page = max(1500, ctx.cfg.research.page_chars_to_model // max(1, len({c.url for c in inp.claims})))
    blocks, seen, pages = [], set(), {}
    for c in inp.claims:
        key = sources.norm_url(c.url)
        if key in seen:
            continue
        seen.add(key)
        page = fetched.get(key)
        if page is None:
            blocks.append(f"Source {c.url}: NOT FETCHED by this mission.")
        else:
            pages[key] = {**page, "text": sources.text_of(ctx.conn, page)}
            blocks.append(f"Source {c.url} (title: {page['title']}):\n<<<\n{pages[key]['text'][:per_page]}\n>>>")
    return "Sources for the claims:\n\n" + "\n\n".join(blocks), {"claim_pages": pages}


DESIGNS_FOLDER = "08 Designs"


def prepare_design(ctx, task_id: int, inp) -> tuple[str, dict]:
    from ..tools import design
    return design.prompt_for(inp.product, inp.mug_colors), {"cfg": ctx.cfg, "task_id": task_id, "render": {}}


def finish_design(inp, data: dict, env: dict) -> dict:
    """Save the SVG master and the print PNG to the vault. The PNG was rendered by the check."""
    from .. import vault
    from ..db import utcnow
    from ..tools import design

    cfg, spec = env["cfg"], design.SPECS[inp.product]
    png = env["render"].get(data["svg"]) or design.render(data["svg"], inp.product)
    folder = vault._abs(cfg, DESIGNS_FOLDER)
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{utcnow().astimezone(cfg.tz):%Y-%m-%d} task-{env['task_id']} {inp.product}"
    (folder / f"{stem}.svg").write_text(data["svg"], encoding="utf-8")
    (folder / f"{stem}.png").write_bytes(png)
    return {**data, "svg_path": f"{DESIGNS_FOLDER}/{stem}.svg", "png_path": f"{DESIGNS_FOLDER}/{stem}.png",
            "print_size": f"{spec.width}x{spec.height} px ({spec.label})", "size_source": spec.source or "unverified"}


def run_printify_update(ctx, task_id: int, inp: PrintifyUpdateIn) -> dict:
    """Owner 2026-12-04: push an accepted listing's text to a live Etsy listing through Printify."""
    from ..tools import printify

    try:
        src = store.get(ctx.conn, inp.listing_task_id)
    except Exception as e:
        raise CannotRun(f"no task #{inp.listing_task_id}") from e
    if src.type != "listing_draft" or src.status != "done" or not (src.progress_note or "").startswith("accepted by lead"):
        raise CannotRun(f"task #{inp.listing_task_id} is not an accepted listing_draft")
    out = src.output or {}
    title, tags = out.get("title", ""), list(out.get("tags") or [])
    desc = out.get("description", "")
    if out.get("ai_disclosure") and out["ai_disclosure"] not in desc:
        desc = f"{desc}\n\n{out['ai_disclosure']}"
    if not (title and tags and desc):
        raise CannotRun(f"listing #{inp.listing_task_id} lacks a title, tags or description")
    try:
        client = ctx.tools.get("printify") or printify.PrintifyClient()
        shop = client.etsy_shop_id()
        product = next((p for p in client.products(shop)
                        if str((p.get("external") or {}).get("id")) == str(inp.etsy_listing_id)), None)
        if product is None:
            raise CannotRun(f"no Printify product is live as Etsy listing {inp.etsy_listing_id}")
        client.update_listing_text(shop, product, title, desc, tags)
    except printify.PrintifyError as e:
        raise CannotRun(str(e)) from e
    return {"etsy_listing_id": inp.etsy_listing_id, "product_id": product["id"], "title": title, "tags": tags[:13]}


def prepare_ip_check(ctx, task_id: int, inp: IpCheckIn) -> tuple[str, dict]:
    """Leads write 'check listing_draft #1367' and expect the checker to see it (#1396: 8 Sonnet checks failed
    with 'nothing was checked'). Paste the text of every task the item names."""
    import json
    import re
    blocks = []
    for n in dict.fromkeys(int(x) for x in re.findall(r"#(\d+)", inp.item)):
        row = ctx.conn.execute("SELECT type, output_json FROM tasks WHERE id=? AND status='done' AND output_json "
                               "IS NOT NULL AND type IN ('listing_draft','design_brief','draft_text','design_file')",
                               (n,)).fetchone()
        if row:
            out = json.loads(row["output_json"])
            out.pop("svg", None)                         # a design is checked by its text, not its markup
            blocks.append(f"Text of task #{n} ({row['type']}):\n{json.dumps(out, ensure_ascii=False)[:4000]}")
    return "\n\n".join(blocks), {}
