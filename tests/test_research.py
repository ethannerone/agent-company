"""M3: web search, fetching, quotes, citation check, fact-checking, roles."""
import json
import threading

import httpx
import pytest

from agentco import budget, events, ladder, vault
from agentco.bootstrap import open_db
from agentco.budget import BudgetParked
from agentco.config import ResearchCfg
from agentco.dispatcher import Context, Dispatcher, build_tools
from agentco.providers.base import Completion, Usage
from agentco.tasks import store
from agentco.tasks.catalog import TBD
from agentco.tools import sources
from agentco.tools.web import FetchError, HttpFetcher, SearchResult

POD = "https://fixtures.agentco.test/pod-economics"
PLANNERS = "https://fixtures.agentco.test/digital-planners"
POD_QUOTE = "A print-on-demand mug costs the seller $7.50 to produce and ship"


class ByTask:
    """Fake provider replying per task type (read from the worker system prompt)."""

    def __init__(self, replies: dict):
        self.replies = {k: list(v) if isinstance(v, list) else [v] for k, v in replies.items()}
        self.calls: list[tuple[str, str]] = []

    def complete(self, req):
        task = req.system.split("## This task: ")[1].split("\n")[0]
        self.calls.append((task, req.model))
        q = self.replies[task]
        r = q.pop(0) if len(q) > 1 else q[0]
        r = r(req) if callable(r) else r
        return Completion(json.dumps(r), Usage(100, 50), req.model, data=r)


@pytest.fixture
def env(cfg):
    conn = open_db(cfg)
    mission = store.create(conn, store.dept_id(conn, "research"), "mission", {"mission": "m"})

    def make(replies, task_type, inp, role=None):
        fake = ByTask(replies)
        ctx = Context(cfg, conn, {"ollama": fake, "anthropic": fake}, threading.Lock(), build_tools(cfg, offline=True))
        tid = store.create(conn, store.dept_id(conn, "research"), task_type, inp, parent_id=mission,
                           agent_id=store.role_agent_id(conn, role) if role else None)
        return ctx, fake, tid

    make.conn, make.mission = conn, mission
    yield make
    conn.close()


def _fetch_reply(quote=POD_QUOTE):
    return {"summary": "s", "key_points": [{"point": "cost", "quote": quote}]}


# ---- helpers ------------------------------------------------------------------------

def test_url_and_quote_normalization():
    assert sources.norm_url("HTTPS://www.Example.com/a/?x=1#frag") == "https://example.com/a?x=1"
    assert sources.urls_in("see (https://x.com/p).") == ["https://x.com/p"]
    assert sources.quote_in("  the SELLER  $7.50", "mug costs the seller $7.50 to")
    assert not sources.quote_in("", "anything")


# ---- web_search (code-only) ------------------------------------------------------------

def test_web_search_runs_without_a_model(env):
    ctx, fake, tid = env({}, "web_search", {"query": "side hustles"}, role="scout")
    r = ladder.run_task(ctx, tid)
    assert r.status == "done" and fake.calls == []
    assert {h["url"] for h in r.output["results"]} >= {POD, PLANNERS}


def test_paid_search_is_gated_and_charged(live_cfg):
    class Paid:
        paid = True

        def search(self, q, n):
            return [SearchResult("t", "https://a.com", "s")]

    conn = open_db(live_cfg)
    ctx = Context(live_cfg, conn, {}, threading.Lock(), {"search": Paid(), "fetch": None})
    tid = store.create(conn, store.dept_id(conn, "research"), "web_search", {"query": "q"})
    assert ladder.run_task(ctx, tid).status == "done"
    assert budget.spent_micro(conn, budget.month_key(live_cfg), "search") == budget.search_cost_micro(live_cfg)
    budget.set_kill_switch(conn, True)
    tid2 = store.create(conn, store.dept_id(conn, "research"), "web_search", {"query": "q2"})
    with pytest.raises(BudgetParked):
        ladder.run_task(ctx, tid2)
    assert store.get(conn, tid2).status == "parked"


# ---- fetch_summarize -------------------------------------------------------------------

def test_fetch_summarize_with_real_quote(env):
    ctx, fake, tid = env({"fetch_summarize": _fetch_reply()}, "fetch_summarize", {"url": POD}, role="reader")
    r = ladder.run_task(ctx, tid)
    assert r.status == "done" and r.tier == "local"
    assert r.output["url"] == POD and r.output["title"].startswith("FIXTURE")  # filled in by code
    assert POD in sources.mission_sources(env.conn, env.mission)  # page is now in the mission's fetched set


def test_invented_quote_escalates(env):
    replies = {"fetch_summarize": [_fetch_reply(quote="Mugs earn $5,000 a month"), _fetch_reply()]}
    ctx, fake, tid = env(replies, "fetch_summarize", {"url": POD})
    r = ladder.run_task(ctx, tid)
    assert r.status == "done" and r.tier == "haiku"
    first = env.conn.execute("SELECT failure_reason FROM task_attempts WHERE task_id=? ORDER BY id", (tid,)).fetchone()
    assert "don't appear on the page" in first["failure_reason"]


def test_unfetchable_page_is_exhausted_without_model_calls(env):
    ctx, fake, tid = env({"fetch_summarize": _fetch_reply()}, "fetch_summarize",
                         {"url": "https://fixtures.agentco.test/missing"})
    r = ladder.run_task(ctx, tid)
    assert r.status == "exhausted" and "cannot run" in r.reason and fake.calls == []


# ---- citation check --------------------------------------------------------------------

def _score(evidence):
    return {"name": "POD mugs", "startup_cost_usd": TBD, "owner_hours_per_week": "4", "time_to_first_dollar": TBD,
            "monthly_income_range_usd": TBD, "risk": "low", "automation_potential": "medium",
            "evidence_strength": "weak", "evidence": evidence, "opinion": "worth a small test"}


def _fetch_pod(env):
    ctx, _, tid = env({"fetch_summarize": _fetch_reply()}, "fetch_summarize", {"url": POD})
    assert ladder.run_task(ctx, tid).status == "done"


def test_score_citing_fetched_page_passes(env):
    _fetch_pod(env)
    ctx, fake, tid = env({"score_opportunity": _score([f"Mug costs $7.50 ({POD})", TBD])},
                         "score_opportunity", {"opportunity": "POD mugs"}, role="analyst")
    assert ladder.run_task(ctx, tid).status == "done"


def test_score_citing_unfetched_page_is_rejected(env):
    """The plan's M3 acceptance test: a fabricated URL is rejected."""
    _fetch_pod(env)
    fake_url = "https://made-up-stats.example/mug-income"
    ctx, fake, tid = env({"score_opportunity": _score([f"Sellers earn $3k/month {fake_url}"])},
                         "score_opportunity", {"opportunity": "POD mugs"})
    r = ladder.run_task(ctx, tid)
    assert r.status == "exhausted" and "never fetched" in r.reason


# ---- verify_claims ---------------------------------------------------------------------

def test_fact_checker_must_mark_unfetched_and_quote_supported(env):
    _fetch_pod(env)
    claims = {"claims": [{"claim": "mugs cost $7.50", "url": POD},
                         {"claim": "planners sell well", "url": PLANNERS}]}  # planners page never fetched
    lazy = {"verdicts": [{"claim": "mugs cost $7.50", "url": POD, "verdict": "supported", "quote": "", "note": ""},
                         {"claim": "planners sell well", "url": PLANNERS, "verdict": "supported",
                          "quote": "30 sales", "note": ""}]}
    good = {"verdicts": [{"claim": "mugs cost $7.50", "url": POD, "verdict": "supported", "quote": POD_QUOTE, "note": ""},
                         {"claim": "planners sell well", "url": PLANNERS, "verdict": "not_fetched", "quote": "",
                          "note": "source not fetched"}]}
    ctx, fake, tid = env({"verify_claims": [lazy, good]}, "verify_claims", claims, role="fact_checker")
    r = ladder.run_task(ctx, tid)
    assert r.status == "done" and r.tier == "sonnet"  # haiku's lazy verdict failed the check
    assert [t for t, _ in fake.calls] == ["verify_claims", "verify_claims"]


def test_verify_prompt_marks_unfetched_sources(env):
    _fetch_pod(env)
    seen = {}

    def reply(req):
        seen["user"] = req.messages[0]["content"]
        return {"verdicts": [{"claim": "c", "url": PLANNERS, "verdict": "not_fetched", "quote": "", "note": ""}]}

    ctx, fake, tid = env({"verify_claims": reply}, "verify_claims", {"claims": [{"claim": "c", "url": PLANNERS}]})
    assert ladder.run_task(ctx, tid).status == "done"
    assert "NOT FETCHED" in seen["user"]


# ---- roles -----------------------------------------------------------------------------

def test_worker_prompt_carries_persona(env):
    seen = {}

    def reply(req):
        seen["system"] = req.system
        return {"ideas": [{"name": f"i{n}", "description": "d", "why_it_might_work": "w"} for n in range(2)]}

    ctx, fake, tid = env({"brainstorm": reply}, "brainstorm", {"topic": "t", "count": 2}, role="scout")
    ladder.run_task(ctx, tid)
    assert "You are Pip, the Scout." in seen["system"] and "labels them as leads" in seen["system"]
    status = env.conn.execute("SELECT status FROM agents WHERE role_key='scout'").fetchone()["status"]
    assert status == "idle"


def test_lead_role_assignment_rules(cfg):
    from agentco.agents.lead import _pick_role
    notes = []
    assert _pick_role(cfg, "research", "reader", "fetch_summarize", notes) == "reader"
    assert _pick_role(cfg, "research", "writer", "fetch_summarize", notes) == "reader"  # wrong role -> fixed
    assert _pick_role(cfg, "research", "scout", "model_opportunity", notes) is None    # nobody in research
    assert len(notes) == 2


# ---- fetcher ---------------------------------------------------------------------------

def test_http_fetcher_respects_robots_and_extracts_text():
    html = "<html><head><title>Mugs</title></head><body><article><p>" + "Real mug data. " * 40 + "</p></article></body></html>"

    def handler(request: httpx.Request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    f = HttpFetcher(ResearchCfg(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    page = f.fetch("https://shop.example/blog")
    assert "Real mug data." in page.text
    with pytest.raises(FetchError, match="robots.txt"):
        f.fetch("https://shop.example/private/x")


def test_http_fetcher_refuses_javascript_only_pages():
    """12-03: Printify's /app pages return only "Loading..." and paid workers summarised eight of them."""
    def handler(request: httpx.Request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="")
        return httpx.Response(200, text="<html><body><div>Loading...</div></body></html>",
                              headers={"content-type": "text/html"})

    f = HttpFetcher(ResearchCfg(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(FetchError, match="JavaScript"):
        f.fetch("https://printify.com/app/products/145")


# ---- end to end (scripted) ---------------------------------------------------------------

def test_research_mission_produces_sourced_shortlist(cfg):
    """Search -> fetch -> score -> fact-check -> close, with every claim citing a fetched page."""

    class Flow:
        def __init__(self):
            self.lead_wakes = 0

        def complete(self, req):
            s, user = req.system, req.messages[0]["content"]
            if s.startswith("# Role: CEO"):
                d = {"assignments": [{"department": "research", "mission": "Find low-capital side businesses"}]
                     if "The owner says" in user else [], "decisions": [], "note": "ok"}
            elif s.startswith("# Role: Department Lead"):
                self.lead_wakes += 1
                done = [int(x.split()[0]) for x in user.split("task #")[1:]]
                reviews = [{"task_id": t, "accept": True, "reason": "ok"} for t in done]
                plan = {
                    1: [{"role": "scout", "type": "web_search", "input_json": json.dumps({"query": "side business"}),
                         "why": "find leads"}],
                    2: [{"role": "reader", "type": "fetch_summarize", "input_json": json.dumps({"url": u}),
                         "why": "read"} for u in (POD, PLANNERS)],
                    3: [{"role": "analyst", "type": "score_opportunity", "why": "score",
                         "input_json": json.dumps({"opportunity": "POD mugs", "evidence": f"$7.50 per mug {POD}"})},
                        {"role": "fact_checker", "type": "verify_claims", "why": "check",
                         "input_json": json.dumps({"claims": [{"claim": "mug costs $7.50", "url": POD}]})}],
                }.get(self.lead_wakes, [])
                d = {"reviews": reviews if self.lead_wakes > 1 else [], "new_tasks": plan,
                     "mission_complete": self.lead_wakes >= 4, "questions_for_ceo": [],
                     "report": f"Shortlist: 1. POD mugs: $7.50 unit cost ({POD}). Income {TBD}."}
            else:
                task = s.split("## This task: ")[1].split("\n")[0]
                if task == "fetch_summarize":
                    text = user.split("<<<\n")[1].split("\n>>>")[0]
                    d = _fetch_reply(quote=text.split(". ")[1])
                elif task == "score_opportunity":
                    d = _score([f"Mug costs $7.50 ({POD})"])
                else:
                    d = {"verdicts": [{"claim": "mug costs $7.50", "url": POD, "verdict": "supported",
                                       "quote": POD_QUOTE, "note": ""}]}
            return Completion(json.dumps(d), Usage(10, 10), req.model, data=d)

    d = Dispatcher(cfg, {"ollama": Flow()}, tools=build_tools(cfg, offline=True))
    events.enqueue(d.conn, "owner_direction", {"text": "Find ways to make money"})
    for _ in range(40):
        if not d.run_once():
            break
    m = d.conn.execute("SELECT * FROM tasks WHERE type='mission'").fetchone()
    assert m["status"] == "done"
    kids = d.conn.execute("SELECT t.type, t.status, a.name FROM tasks t LEFT JOIN agents a ON a.id=t.agent_id "
                          "WHERE parent_id=? ORDER BY t.id", (m["id"],)).fetchall()
    assert [(k["type"], k["status"], k["name"]) for k in kids] == [
        ("web_search", "done", "Pip"), ("fetch_summarize", "done", "Quill"), ("fetch_summarize", "done", "Quill"),
        ("score_opportunity", "done", "Vera"), ("verify_claims", "done", "Hawk")]
    fetched = sources.mission_sources(d.conn, m["id"])
    report = json.loads(m["output_json"])["report"]
    assert all(u in fetched for u in sources.urls_in(report))
    assert d.conn.execute("SELECT COUNT(*) n FROM events WHERE status='failed'").fetchone()["n"] == 0


def test_archive_and_cache_copies_are_refused():
    from agentco.config import ResearchCfg
    from agentco.tools.web import FetchError, HttpFetcher, is_proxy
    assert is_proxy("https://web.archive.org/web/2025/https://www.etsy.com/legal/fees")
    assert is_proxy("https://archive.ph/abc") and not is_proxy("https://www.etsy.com/legal/fees")

    class NoNet:
        def get(self, *a, **k):
            raise AssertionError("must not touch the network")

    with pytest.raises(FetchError, match="archive"):
        HttpFetcher(ResearchCfg(), client=NoNet()).fetch("https://web.archive.org/web/2026/https://support.rover.com/x")


def test_fetch_gap_points_do_not_fail_the_quote_check():
    from agentco.tasks.catalog import CATALOG, FetchIn, FetchOut
    tt = CATALOG["fetch_summarize"]
    env = {"page": {"title": "Fees", "text": "The listing fee is $0.20 per item."}}
    out = FetchOut(summary="s", key_points=[{"point": "Listing fee $0.20", "quote": "listing fee is $0.20"},
                                            {"point": "Final value fee % not stated", "quote": "[TBD: no evidence]"}])
    inp = FetchIn(url="https://example.com/fees")
    assert all(c(inp, out, env) is None for c in tt.checks)
    data = tt.finish(inp, out.model_dump(), env)
    assert [k["point"] for k in data["key_points"]] == ["Listing fee $0.20"]
    assert data["not_on_page"] == ["Final value fee % not stated"] and data["title"] == "Fees"
    bad = FetchOut(summary="s", key_points=[{"point": "p", "quote": "invented words"}])
    assert tt.checks[0](inp, bad, env)


def test_lead_sees_sites_that_refused_fetches(conn):
    from agentco.agents import context as cx
    from agentco.tasks import store
    dept = store.dept_id(conn, "research")
    for i in range(2):
        t = store.create(conn, dept, "fetch_summarize", {"url": f"https://www.etsy.com/p{i}"})
        store.update(conn, t, status="exhausted",
                     progress_note=f"cannot run: couldn't fetch https://www.etsy.com/p{i}: HTTP 403 for https://www.etsy.com/p{i}")
    assert "etsy.com (2x)" in cx.refusing_sites(conn)
    assert cx.refusing_sites(conn, days=0) == "" or "etsy" in cx.refusing_sites(conn, days=0)


def _tiny_pdf(text: str) -> bytes:
    """A one-page PDF with a real text layer, built by hand (no PDF writer needed)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{off:010d} 00000 n \n".encode() for off in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out


def test_http_fetcher_reads_pdfs():
    pdf = _tiny_pdf("Outputs may be used commercially")

    def handler(request: httpx.Request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=pdf, headers={"content-type": "application/pdf"})

    f = HttpFetcher(ResearchCfg(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert "Outputs may be used commercially" in f.fetch("https://vendor.example/terms.pdf").text


def test_quotes_match_across_typographic_apostrophes():
    from agentco.tools.sources import quote_in
    assert quote_in("if it's purchased", "Auto-renewed listings repost a listing if it’s purchased from your shop")
    assert quote_in("fees – 6.5%", "Transaction fees — 6.5%")
    assert not quote_in("if it is purchased", "if it’s purchased")


def test_pages_fetched_by_another_mission_are_citable(conn, cfg):
    """Finance may cite fees Research already fetched; a page nobody fetched is still rejected."""
    import threading
    from agentco.dispatcher import Context
    from agentco.ladder import run_task
    from agentco.tasks import store
    from agentco.tools import sources
    from agentco.providers.base import Completion, Usage

    fees = "https://help.etsy.com/fees"
    research = store.create(conn, store.dept_id(conn, "research"), "mission", {"mission": "fees"})
    fetch = store.create(conn, store.dept_id(conn, "research"), "fetch_summarize", {"url": fees}, parent_id=research)
    sources.link(conn, fetch, sources.save(conn, fees, "Etsy fees", "The transaction fee is 6.5%."))
    finance = store.create(conn, store.dept_id(conn, "finance"), "mission", {"mission": "model"})
    tid = store.create(conn, store.dept_id(conn, "finance"), "model_opportunity", {"opportunity": "printables"},
                       parent_id=finance)
    seen = {}

    class Modeler:
        def complete(self, req):
            seen["prompt"] = req.messages[0]["content"]
            data = {"assumptions": [{"name": "Transaction fee", "value": "6.5%", "source": fees}],
                    "monthly_costs_usd": "[TBD: no evidence]", "monthly_revenue_range_usd": "[TBD: no evidence]",
                    "break_even": "[TBD: no evidence]", "risks": [], "notes": ""}
            return Completion(json.dumps(data), Usage(1, 1), req.model, data=data)

    ctx = Context(cfg, conn, {"ollama": Modeler()}, threading.Lock())
    assert run_task(ctx, tid).status == "done"
    assert "Only these URLs may be cited" in seen["prompt"] and fees.replace("https://", "") in seen["prompt"]


def test_shop_task_checks():
    from agentco.tasks.catalog import (CATALOG, DesignBriefIn, DesignBriefOut, IpCheckIn, IpCheckOut, ListingIn,
                                       ListingOut)
    lst = CATALOG["listing_draft"].checks[0]
    inp = ListingIn(product="mug", concept="c")
    ok = ListingOut(title="Funny Cat Dad Mug", tags=["cat dad mug", "funny mug"], description="Made with AI.",
                    ai_disclosure="This design was created with AI tools.")
    assert lst(inp, ok, {}) is None
    assert "handmade" in lst(inp, ok.model_copy(update={"description": "Handmade with love"}), {})
    assert "20 characters" in lst(inp, ok.model_copy(update={"tags": ["a tag that is much too long here"]}), {})
    assert "13" in lst(inp, ok.model_copy(update={"tags": [f"t{i}" for i in range(14)]}), {})
    assert "AI" in lst(inp, ok.model_copy(update={"ai_disclosure": ""}), {})

    ip = CATALOG["ip_check"].checks[0]
    assert ip(IpCheckIn(item="x"), IpCheckOut(verdict="revise", issues=[]), {})
    assert ip(IpCheckIn(item="x"), IpCheckOut(verdict="pass", issues=[]), {}) is None

    d = CATALOG["design_brief"].checks[0]
    src = {"sources": {"https://example.com/trends": {"url": "https://example.com/trends"}}}
    c = {"name": "n", "description": "d", "style": "s", "text_on_item": "", "image_prompt": "p",
         "inspired_by": ["cat-dad puns sell https://example.com/trends"]}
    out = DesignBriefOut(concepts=[c, c, c])
    assert d(DesignBriefIn(niche="cats", count=3), out, src) is None
    unsourced = DesignBriefOut(concepts=[{**c, "inspired_by": ["[TBD: no evidence]"]}] * 3)
    assert "grounded" in d(DesignBriefIn(niche="cats", count=3), unsourced, src)


def test_citable_list_shows_the_missions_own_pages_even_with_many_older_pages(env):
    """The citable-URL list is capped; the mission's own (newest) pages must not be cut off by older ones."""
    for i in range(80):
        sources.save(env.conn, f"https://old.example/page-{i}", f"old {i}", "old text")
    _fetch_pod(env)
    prompts = []
    ctx, fake, tid = env({"score_opportunity": lambda req: prompts.append(req.messages[0]["content"])
                          or _score([f"Mug costs $7.50 ({POD})"])},
                         "score_opportunity", {"opportunity": "POD mugs"}, role="analyst")
    ladder.run_task(ctx, tid)
    assert POD in prompts[0]


def test_http_fetcher_stops_reading_oversized_pages(monkeypatch):
    """Size is checked while streaming: a huge body is never read into memory in full."""
    from agentco.tools import web
    monkeypatch.setattr(web, "MAX_BYTES", 1000)
    served = []

    def chunks():
        for _ in range(100):
            served.append(1)
            yield b"x" * 500

    def handler(request: httpx.Request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/declared":
            return httpx.Response(200, content=b"x" * 5000, headers={"content-type": "text/html"})
        if request.url.path == "/video":
            return httpx.Response(200, content=chunks(), headers={"content-type": "video/mp4"})
        return httpx.Response(200, content=chunks(), headers={"content-type": "text/html"})

    f = HttpFetcher(ResearchCfg(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(FetchError, match="too large"):
        f.fetch("https://big.example/declared")   # Content-Length over the limit
    with pytest.raises(FetchError, match="too large"):
        f.fetch("https://big.example/stream")     # no length: stopped mid-stream
    assert len(served) < 10
    served.clear()
    with pytest.raises(FetchError, match="content-type"):
        f.fetch("https://big.example/video")      # wrong type: rejected before reading
    assert len(served) == 0


# ---- design files ---------------------------------------------------------------------

def design_mug():
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2475 1155"><text x="1237" y="600" font-family="Pacifico" font-size="200" text-anchor="middle" '
            'fill="#c2185b">Best <tspan>Nana</tspan> Ever</text></svg>')


def test_design_file_task_saves_svg_and_png(env, cfg):
    ctx, fake, tid = env({"design_file": [{"svg": design_mug().replace("Nana", "Mom"), "notes": "n"},
                                          {"svg": design_mug(), "notes": "pink script"}]},
                         "design_file", {"product": "mug", "concept": "pink script", "text": "Best Nana Ever"})
    r = ladder.run_task(ctx, tid)
    assert r.status == "done", r.reason
    assert len(fake.calls) == 2           # first try had the wrong words: retried
    assert r.output["png_path"].startswith("08 Designs/") and r.output["size_source"].startswith("https://")
    assert vault._abs(cfg, r.output["png_path"]).read_bytes()[:4] == b"\x89PNG"
    assert vault._abs(cfg, r.output["svg_path"]).read_text() == design_mug()
    assert store.get(ctx.conn, tid).status == "done"


def test_lead_sees_previews_of_designs_awaiting_review(env, cfg, monkeypatch):
    from agentco.agents import lead
    ctx, _, tid = env({"design_file": [{"svg": design_mug(), "notes": "n"}]},
                      "design_file", {"product": "mug", "concept": "c", "text": "Best Nana Ever"})
    assert ladder.run_task(ctx, tid).status == "done"
    mid = store.get(ctx.conn, tid).parent_id
    assert lead._with_designs(ctx.conn, cfg, mid, "msg") == "msg"        # local model: text only
    monkeypatch.setattr(type(cfg), "model_for", lambda self, tier: "anthropic/claude-sonnet-5-5")
    blocks = lead._with_designs(ctx.conn, cfg, mid, "msg")
    assert [b["type"] for b in blocks] == ["text", "text", "image"] and f"#{tid}" in blocks[1]["text"]
    store.update(ctx.conn, tid, progress_note="accepted by lead: fine")
    assert lead._with_designs(ctx.conn, cfg, mid, "msg") == "msg"        # already reviewed: no image


def test_accepted_designs_go_to_the_owner_for_review(env, cfg):
    from agentco import decisions
    from agentco.agents import lead
    ctx, _, tid = env({"design_file": [{"svg": design_mug(), "notes": "n"}]},
                      "design_file", {"product": "mug", "concept": "c", "text": "Best Nana Ever"})
    assert ladder.run_task(ctx, tid).status == "done"
    mid = store.get(ctx.conn, tid).parent_id
    assert lead.design_review(ctx.conn, cfg, mid) is None             # not accepted yet: nothing to review
    store.update(ctx.conn, tid, progress_note="accepted by lead: clean")
    did = lead.close_without_lead(ctx.conn, cfg, mid, "done")
    row = decisions.get(ctx.conn, did)
    assert row["kind"] == "design_review" and row["blocking"]
    assert "![[08 Designs/" in vault._abs(cfg, row["vault_path"]).read_text()
    assert lead.design_review(ctx.conn, cfg, mid) is None             # retry-safe: one review per mission


def test_approved_design_review_writes_a_launch_pack(env, cfg):
    from agentco import decisions
    from agentco.agents import lead
    ctx, _, tid = env({"design_file": [{"svg": design_mug(), "notes": "n"}]},
                      "design_file", {"product": "mug", "concept": "c", "text": "Best Nana Ever"})
    assert ladder.run_task(ctx, tid).status == "done"
    mid = store.get(ctx.conn, tid).parent_id
    store.update(ctx.conn, tid, progress_note="accepted by lead: clean")
    lst = store.create(ctx.conn, store.get(ctx.conn, tid).department_id, "listing_draft",
                       {"product": "mug", "concept": "Mug text: 'Best Nana Ever'"}, parent_id=mid)
    store.update(ctx.conn, lst, status="done", progress_note="accepted by lead: ok",
                 output={"title": "Best Nana Ever Mug", "tags": ["nana mug"], "description": "d", "ai_disclosure": "AI"})
    did = lead.close_without_lead(ctx.conn, cfg, mid, "done")
    assert decisions.answer(ctx.conn, cfg, did, "3 change the font")      # changes: no pack
    assert not list((vault.root(cfg) / "02 Reports" / "Shop").glob("Launch pack*"))
    ctx.conn.execute("UPDATE decisions SET status='open' WHERE id=?", (did,))
    assert decisions.answer(ctx.conn, cfg, did, "looks good, approve all")
    note = next((vault.root(cfg) / "02 Reports" / "Shop").glob("Launch pack*")).read_text()
    assert "Best Nana Ever Mug" in note and "How to post" in note and "![[08 Designs/" in note


def test_approved_designs_upload_to_printify_once(env, cfg):
    from agentco import decisions, events as ev_mod
    from agentco.agents import lead
    from agentco.printify_uploads import on_printify_upload

    class FakePrintify:
        calls = []

        def upload_image(self, name, png):
            FakePrintify.calls.append(name)
            assert png[:4] == b"\x89PNG"
            return {"id": f"up{len(FakePrintify.calls)}"}

    ctx, _, tid = env({"design_file": [{"svg": design_mug(), "notes": "n"}]},
                      "design_file", {"product": "mug", "concept": "c", "text": "Best Nana Ever"})
    assert ladder.run_task(ctx, tid).status == "done"
    mid = store.get(ctx.conn, tid).parent_id
    store.update(ctx.conn, tid, progress_note="accepted by lead: clean")
    did = lead.close_without_lead(ctx.conn, cfg, mid, "done")
    assert decisions.answer(ctx.conn, cfg, did, "1")
    ev = ctx.conn.execute("SELECT * FROM events WHERE type='printify_upload'").fetchone()
    assert ev is not None
    ctx.tools["printify"] = FakePrintify()
    e = ev_mod.Event.from_row(ev)
    on_printify_upload(ctx, e)
    on_printify_upload(ctx, e)                       # a retry doesn't upload again
    assert FakePrintify.calls == [f"{tid} Best Nana Ever.png"]
    assert ctx.conn.execute("SELECT upload_id FROM printify_uploads WHERE task_id=?", (tid,)).fetchone()[0] == "up1"


def test_approved_mug_with_listing_becomes_one_unpublished_draft(env, cfg):
    from agentco import decisions, events as ev_mod
    from agentco.agents import lead
    from agentco.printify_uploads import on_printify_upload
    from agentco.tools import printify

    class FakePrintify:
        bodies = []

        def upload_image(self, name, png):
            return {"id": "up1"}

        def etsy_shop_id(self):
            return 7

        def create_draft_product(self, shop_id, body):
            FakePrintify.bodies.append((shop_id, body))
            return {"id": "prod1"}

    ctx, _, tid = env({"design_file": [{"svg": design_mug(), "notes": "n"}]},
                      "design_file", {"product": "mug", "concept": "c", "text": "Best Nana Ever"})
    assert ladder.run_task(ctx, tid).status == "done"
    mid = store.get(ctx.conn, tid).parent_id
    store.update(ctx.conn, tid, progress_note="accepted by lead: clean")
    lst = store.create(ctx.conn, store.get(ctx.conn, tid).department_id, "listing_draft",
                       {"product": "mug", "concept": "Mug text: 'Best Nana Ever'"}, parent_id=mid)
    store.update(ctx.conn, lst, status="done", progress_note="accepted by lead: ok",
                 output={"title": "Best Nana Ever Mug", "tags": ["nana mug"], "description": "AI used.",
                         "ai_disclosure": "AI"})
    did = lead.close_without_lead(ctx.conn, cfg, mid, "done")
    assert decisions.answer(ctx.conn, cfg, did, "1")
    ctx.tools["printify"] = FakePrintify()
    e = ev_mod.Event.from_row(ctx.conn.execute("SELECT * FROM events WHERE type='printify_upload'").fetchone())
    on_printify_upload(ctx, e)
    on_printify_upload(ctx, e)                                   # retry: no second draft
    assert len(FakePrintify.bodies) == 1
    shop, body = FakePrintify.bodies[0]
    assert shop == 7 and body["title"] == "Best Nana Ever Mug" and body["variants"][0]["price"] == 1499
    assert body["print_areas"][0]["background"].upper() == "#FFFFFF" and "publish" not in str(body).lower()
    # The client can't publish drafts or touch orders (owner rule): no such methods exist. The one method that
    # pushes to Etsy updates the text of a product that is already live (owner 2026-12-04).
    assert not [m for m in dir(printify.PrintifyClient) if "publish" in m or "order" in m]
    import pytest
    with pytest.raises(printify.PrintifyError, match="not live"):
        printify.PrintifyClient(client=object()).update_listing_text(7, {"id": "d1", "external": None}, "t", "d", ["x"])


def test_printify_update_pushes_accepted_listing_text_to_a_live_product(env, cfg):
    """Owner 2026-12-04: agents apply listing rewrites themselves instead of handing the owner a to-do."""
    from agentco.tools import printify
    calls = []

    class FakeHttp:
        def request(self, method, path, **kw):
            calls.append((method, path, kw.get("json"), kw.get("params")))
            import httpx
            if path == "shops.json":
                return httpx.Response(200, json=[{"id": 7, "sales_channel": "etsy"}])
            if path.endswith("products.json"):
                page = kw["params"]["page"]
                data = [{"id": "live1", "external": {"id": "4630139164"}}] if page == 2 else [{"id": "d0", "external": None}]
                return httpx.Response(200, json={"data": data, "last_page": 2})
            return httpx.Response(200, json={})

    ctx, _, tid = env({}, "listing_draft", {"product": "mug", "concept": "Teacher retirement"})
    store.update(ctx.conn, tid, status="done", progress_note="accepted by lead: ok",
                 output={"title": "Teacher Retirement Mug", "tags": ["teacher gift"], "description": "A mug.",
                         "ai_disclosure": "Designed with AI."})
    ctx.tools["printify"] = printify.PrintifyClient(client=FakeHttp())
    up = store.create(ctx.conn, store.get(ctx.conn, tid).department_id, "printify_update",
                      {"etsy_listing_id": 4630139164, "listing_task_id": tid}, parent_id=store.get(ctx.conn, tid).parent_id)
    r = ladder.run_task(ctx, up)
    assert r.status == "done" and r.output["product_id"] == "live1"
    put = next(c for c in calls if c[0] == "PUT")
    assert put[1] == "shops/7/products/live1.json" and put[2]["title"] == "Teacher Retirement Mug"
    assert "Designed with AI." in put[2]["description"]
    pub = next(c for c in calls if c[1].endswith("publish.json"))
    assert pub[2]["images"] is False and pub[2]["variants"] is False and pub[2]["title"] is True
    # A listing the lead hasn't accepted is refused before any Printify call.
    calls.clear()
    store.update(ctx.conn, tid, progress_note="rejected")
    bad = store.create(ctx.conn, store.get(ctx.conn, tid).department_id, "printify_update",
                       {"etsy_listing_id": 4630139164, "listing_task_id": tid}, parent_id=store.get(ctx.conn, tid).parent_id)
    assert ladder.run_task(ctx, bad).status == "exhausted" and not calls


def test_shop_dashboard_lists_pending_and_approved_designs(env, cfg):
    from fastapi.testclient import TestClient

    from agentco import decisions
    from agentco.agents import lead
    from agentco.api.app import create_app
    from agentco.shop_dashboard import dashboard
    ctx, _, tid = env({"design_file": [{"svg": design_mug(), "notes": "n"}]},
                      "design_file", {"product": "mug", "concept": "c", "text": "Best Nana Ever"})
    assert ladder.run_task(ctx, tid).status == "done"
    mid = store.get(ctx.conn, tid).parent_id
    store.update(ctx.conn, tid, progress_note="accepted by lead: clean")
    did = lead.close_without_lead(ctx.conn, cfg, mid, "done")
    d = dashboard(ctx.conn, cfg)
    assert [x["task_id"] for x in d["pending"]] == [tid] and d["approved"] == []
    ctx.conn.execute("INSERT INTO shop_listing_daily(day, listing_id, title, price, views, favorites) "
                     "VALUES ('2026-12-01', 5, 'Best Nana Ever Mug 11oz', 19.95, 4, 1)")
    assert decisions.answer(ctx.conn, cfg, did, "1")
    d = dashboard(ctx.conn, cfg)
    assert d["pending"] == [] and d["approved"][0]["etsy"]["price"] == 19.95
    assert d["approved"][0]["background"] is None and d["approved"][0]["printify"] == "not uploaded"
    ctx.conn.execute("INSERT INTO design_flags(task_id, status) VALUES (?, 'dropped')", (tid,))
    assert dashboard(ctx.conn, cfg)["approved"] == []          # dropped designs leave uploads and the list
    api = TestClient(create_app(cfg))
    r = api.get(f"/api/designs/{tid}.png")
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
    assert api.get("/api/designs/999999.png").status_code == 404
    assert "designs" in api.get("/api/rooms/shop").json()


def test_a_redo_with_the_same_text_replaces_the_original(conn):
    from agentco.agents import lead
    dept = store.dept_id(conn, "shop")
    mid = store.create(conn, dept, "mission", {"mission": "m"})
    ids = []
    for text in ("My yarn stash has its own zip code", "Chief Treat Negotiator", "My Yarn Stash Has Its Own Zip Code"):
        t = store.create(conn, dept, "design_file", {"product": "mug", "concept": "c", "text": text}, parent_id=mid)
        store.update(conn, t, status="done", progress_note="accepted by lead: fine", output={})
        ids.append(t)
    old = store.create(conn, dept, "design_file", {"product": "mug", "concept": "c", "text": "x"}, parent_id=mid)
    store.update(conn, old, status="done", progress_note="accepted by lead: superseded by a redo", output={})
    assert [r["id"] for r in lead.accepted_designs(conn, mid)] == [ids[1], ids[2]]   # the redo, not the original


def test_ip_check_sees_the_text_of_the_listing_it_names(env, cfg):
    """#1396: leads wrote 'check listing_draft #1367' and 8 Sonnet checks failed because the text wasn't there."""
    from agentco.tasks import steps
    from agentco.tasks.catalog import IpCheckIn
    ctx, _, tid = env({}, "listing_draft", {"product": "mug", "concept": "Cat mom"})
    store.update(ctx.conn, tid, status="done", output={"title": "Cat Mom Mug", "tags": ["cat mom"],
                                                       "description": "A mug.", "ai_disclosure": "AI used."})
    extra, _ = steps.prepare_ip_check(ctx, tid, IpCheckIn(item=f"Check listing_draft task #{tid} and #999999."))
    assert f"Text of task #{tid}" in extra and "Cat Mom Mug" in extra and "#999999" not in extra
