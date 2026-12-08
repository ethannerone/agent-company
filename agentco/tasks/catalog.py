"""Worker task types: what goes in, what must come out, and the objective checks.

A task type fixes its starting tier on the ladder (local -> haiku -> sonnet), the
pydantic model the output must validate against, checks that return a failure
reason (or None), and whether two samples must agree (consensus).

Some types have a `prepare` step (plain code that runs before the model, e.g.
fetching a page) or are entirely code (`runner`, e.g. web search: no model call).

Checks receive an `env` with the mission's fetched sources, so a citation is only
valid if this mission actually fetched that page ("citation check").
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..schemas import strict_schema
from ..tools.sources import norm_url, quote_in, urls_in

TBD = "[TBD: no evidence]"

Check = Callable[[BaseModel, BaseModel, dict], str | None]  # (input, output, env) -> failure reason


class CannotRun(Exception):
    """The task can't be done by any model (e.g. the page can't be fetched). No escalation."""


# ---- inputs -----------------------------------------------------------------------

class WebSearchIn(BaseModel):
    query: str
    purpose: str = ""


class EtsySearchIn(BaseModel):
    keywords: str = Field(description="What a buyer would type, e.g. 'funny cat mug'.")
    limit: int = Field(default=25, ge=1, le=100)
    sort_on: Literal["score", "created", "price"] = "score"
    shop_names: list[str] = Field(default=[], max_length=10, description="Optional: shop names to check. Each is "
                                  "looked up on Etsy and reported as taken or free, with similar existing shop names.")


class PrintifyUpdateIn(BaseModel):
    etsy_listing_id: int = Field(description="The live Etsy listing to update (its number from the shop data).")
    listing_task_id: int = Field(description="The accepted listing_draft task whose title, tags and description "
                                             "replace the live text. It must have passed ip_check.")


class PrintifyUpdateOut(BaseModel):
    etsy_listing_id: int
    product_id: str
    title: str
    tags: list[str]


class FetchIn(BaseModel):
    url: str
    focus: str = Field(default="", description="What to look for on the page.")


class SummarizeIn(BaseModel):
    text: str
    focus: str = ""


class ExtractIn(BaseModel):
    text: str
    fields: list[str]


class BrainstormIn(BaseModel):
    topic: str
    count: int = Field(default=8, ge=1, le=20)
    constraints: str = ""


class ScoreIn(BaseModel):
    opportunity: str
    evidence: str = Field(default="", description="Findings so far, each with its source URL.")


class ClaimIn(BaseModel):
    claim: str
    url: str


class VerifyIn(BaseModel):
    claims: list[ClaimIn]


class ModelIn(BaseModel):
    opportunity: str
    evidence: str = ""


class DraftIn(BaseModel):
    brief: str
    max_words: int = 300


class DesignBriefIn(BaseModel):
    niche: str = Field(description="e.g. 'cat-dad humor mugs'")
    product: str = Field(default="mug", description="mug, hat, t-shirt, printable, ...")
    evidence: str = Field(default="", description="What already sells in this niche, each finding with its source URL.")
    count: int = Field(default=5, ge=1, le=12)


class ListingIn(BaseModel):
    product: str
    concept: str = Field(description="The approved design concept (name, description, text on the item).")
    keywords: str = Field(default="", description="Search terms buyers use, from Research/Etsy data.")


class DesignFileIn(BaseModel):
    product: Literal["mug", "mug_color", "tee", "hat", "logo"]

    @field_validator("product", mode="before")
    @classmethod
    def _product_word(cls, v):
        """Leads write '11oz mug' or 'Gildan 5000 tee'; map those to the spec key."""
        s = str(v).lower()
        if s.strip() in ("mug_color", "mug_colour"):   # 12-05: the spec key itself was being mapped to "mug"
            return "mug_color"
        if "logo" in s or "icon" in s:
            return "logo"
        if "mug" in s:
            import re
            from ..tools.design import MUG_COLORS
            colored = re.search(r"\bcolou?red\b|\b(" + "|".join(c.lower() for c in MUG_COLORS) + r")\b", s)
            return "mug_color" if colored else "mug"
        if any(w in s for w in ("hat", "cap")):
            return "hat"
        if any(w in s for w in ("tee", "shirt", "sweatshirt", "hoodie", "crewneck")):
            return "tee"
        return v
    concept: str = Field(description="The approved concept: layout, style, colours, mood.")
    text: str = Field(default="", description="Exact words printed on the item, or '' for none.")
    mug_colors: list[str] = Field(default=[], max_length=11, description=(
        "Coloured mug only: the mug body colours this design is offered in (buyers pick one), from Almond, Black, "
        "Wedgewood Blue, Burgundy, Bright Yellow, Purple, Cobalt, Forest Green, Navy Blue, Red, Orange."))

    @field_validator("mug_colors", mode="before")
    @classmethod
    def _colour_names(cls, v):
        from ..tools.design import MUG_COLORS
        by_key = {k.lower().replace(" ", ""): k for k in MUG_COLORS}
        return [by_key.get(str(c).lower().replace(" ", "").replace("wedgwood", "wedgewood"), c) for c in (v or [])]

    @model_validator(mode="after")
    def _colours_mean_the_coloured_mug(self):
        """12-05: leads sent product 'mug' with mug_colors, so cream art was drawn for (and drafted on) the white
        mug. A design with mug colours is a coloured-mug design."""
        if self.product == "mug" and self.mug_colors:
            self.product = "mug_color"
        return self


class IpCheckIn(BaseModel):
    item: str = Field(description="A design concept or listing draft (title, tags, description, text on the item).")


# ---- outputs ----------------------------------------------------------------------

class Hit(BaseModel):
    title: str
    url: str
    snippet: str


class WebSearchOut(BaseModel):
    query: str
    results: list[Hit]


class EtsyHit(BaseModel):
    title: str
    url: str
    price: float | None
    currency: str
    favorites: int | None
    tags: list[str]
    shop_name: str = ""
    shop_sales: int | None = None
    shop_reviews: int | None = None


class EtsySearchOut(BaseModel):
    keywords: str
    source_url: str = ""   # the saved search, citable for the median/range figures (#1546: 9 scores had no URL)
    listings: int
    median_price: float | None
    price_range: list[float] | None
    median_favorites: float | None
    top_tags: list[str]
    results: list[EtsyHit]
    shop_names: dict[str, dict] = {}


class Concept(BaseModel):
    name: str
    description: str
    style: str
    text_on_item: str = Field(description="Exact words printed on the product, or '' for none.")
    inspired_by: list[str] = Field(description="The popular pattern each idea builds on, each with its source URL, or "
                                               f"'{TBD}'. A pattern (theme, style, format), never a copied design.")
    image_prompt: str = Field(description="Prompt for the image tool. Original artwork only: no brands, characters, "
                                          "logos or real people.")


class DesignBriefOut(BaseModel):
    concepts: list[Concept]


class ListingOut(BaseModel):
    title: str = Field(description="At most 140 characters, front-loaded with what buyers search for.")
    tags: list[str] = Field(description="Up to 13 tags, each at most 20 characters.")

    @field_validator("tags")
    @classmethod
    def _etsy_tags(cls, v):
        """Models miscount characters: drop tags over Etsy's 20-char limit and repeats rather than fail the
        whole draft (#635, 2026-12-01). An empty result still fails the listing check."""
        out, seen = [], set()
        for t in v:
            t = t.strip()
            if t and len(t) <= 20 and t.lower() not in seen:
                seen.add(t.lower())
                out.append(t)
        return out[:13]
    description: str
    ai_disclosure: str = Field(description="The sentence telling buyers AI was used to create the design.")


class DesignFileOut(BaseModel):
    svg: str = Field(description="The complete SVG document, starting with <svg.")
    notes: str = Field(description="One or two sentences: layout, fonts and colours used.")


class IpIssue(BaseModel):
    text: str = Field(description="The exact words or element at risk.")
    reason: str = Field(description="Why: trademark, copyrighted phrase/character, real person, Etsy AI rule, ...")
    fix: str


class IpCheckOut(BaseModel):
    verdict: Literal["pass", "revise", "block"]
    issues: list[IpIssue]


class KeyPoint(BaseModel):
    point: str
    quote: str = Field(description="Exact words copied from the page that support the point.")


class FetchOut(BaseModel):
    summary: str
    key_points: list[KeyPoint]


class SummarizeOut(BaseModel):
    summary: str
    key_points: list[str]


class Field_(BaseModel):
    name: str
    value: str


class ExtractOut(BaseModel):
    fields: list[Field_]


class Idea(BaseModel):
    name: str
    description: str
    why_it_might_work: str


class BrainstormOut(BaseModel):
    ideas: list[Idea]


Level = Literal["low", "medium", "high"]


class ScoreOut(BaseModel):
    name: str
    startup_cost_usd: str
    owner_hours_per_week: str
    time_to_first_dollar: str
    monthly_income_range_usd: str
    risk: Level
    automation_potential: Level
    evidence_strength: Literal["none", "weak", "moderate", "strong"]
    evidence: list[str] = Field(description=f"Each item: a factual claim followed by its source URL, or '{TBD}'.")
    opinion: str = Field(description="The agent's own judgement, clearly separate from evidence.")


Verdict = Literal["supported", "partly_supported", "unsupported", "not_fetched"]


class ClaimVerdict(BaseModel):
    claim: str
    url: str
    verdict: Verdict
    quote: str = Field(description="Exact words from the source that support the claim; empty if none.")
    note: str


class VerifyOut(BaseModel):
    verdicts: list[ClaimVerdict]


class Assumption(BaseModel):
    name: str
    value: str
    source: str = Field(description=f"Source URL, or '{TBD}'.")


class ModelOut(BaseModel):
    assumptions: list[Assumption]
    monthly_costs_usd: str
    monthly_revenue_range_usd: str
    break_even: str
    risks: list[str]
    notes: str


class DraftOut(BaseModel):
    text: str


# ---- checks -----------------------------------------------------------------------

def _fetched(env: dict) -> dict:
    return env.get("sources", {})


def _citations_fetched(texts: list[str], env: dict) -> str | None:
    """Every URL cited must be a page we really fetched (this mission, or the company in the last 60 days)."""
    fetched = _fetched(env)
    bad = sorted({u for t in texts for u in urls_in(t) if u not in fetched})
    return f"cites page(s) the team never fetched: {bad[:3]}" if bad else None


def _extract_has_all_fields(inp: ExtractIn, out: ExtractOut, env: dict) -> str | None:
    missing = set(inp.fields) - {f.name for f in out.fields}
    return f"missing fields: {sorted(missing)}" if missing else None


def _brainstorm_count(inp: BrainstormIn, out: BrainstormOut, env: dict) -> str | None:
    names = [i.name.strip().lower() for i in out.ideas]
    if len(set(names)) != len(names):
        return "duplicate idea names"
    if len(out.ideas) < inp.count:
        return f"asked for {inp.count} ideas, got {len(out.ideas)}"
    return None


def _is_gap(k: "KeyPoint") -> bool:
    """A key point that reports something the page does NOT say (quote is TBD or empty)."""
    q = k.quote.strip().strip("'\"")
    return not q or q == TBD


def _fetch_quotes_on_page(inp: FetchIn, out: FetchOut, env: dict) -> str | None:
    page = env.get("page") or {}
    if not out.key_points:
        return "no key points"
    bad = [k.quote for k in out.key_points if not _is_gap(k) and not quote_in(k.quote, page.get("text", ""))]
    return f"{len(bad)} quote(s) don't appear on the page, e.g. {bad[0][:120]!r}" if bad else None


def _finish_fetch(inp: FetchIn, data: dict, env: dict) -> dict:
    """Add what code knows (URL, title) and move 'not on this page' points out of the quoted key points."""
    points = [KeyPoint(**k) for k in data.get("key_points", [])]
    return {"url": inp.url, "title": env.get("page", {}).get("title", ""), **data,
            "key_points": [k.model_dump() for k in points if not _is_gap(k)],
            "not_on_page": [k.point for k in points if _is_gap(k)]}


def _score_sourced(inp: ScoreIn, out: ScoreOut, env: dict) -> str | None:
    """No claim without a source: every evidence line cites a URL or says TBD."""
    bad = [e for e in out.evidence if not urls_in(e) and TBD not in e]
    if bad:
        return f"{len(bad)} evidence item(s) have neither a source URL nor '{TBD}': {bad[0][:120]!r}"
    if out.evidence_strength != "none" and not any(urls_in(e) for e in out.evidence):
        return f"evidence_strength={out.evidence_strength} but no evidence item cites a URL"
    return _citations_fetched(out.evidence, env)


def _verify_complete_and_honest(inp: VerifyIn, out: VerifyOut, env: dict) -> str | None:
    if len(out.verdicts) != len(inp.claims):
        return f"{len(inp.claims)} claims but {len(out.verdicts)} verdicts"
    fetched, texts = _fetched(env), env.get("claim_pages", {})
    for c, v in zip(inp.claims, out.verdicts):
        page = fetched.get(norm_url(c.url))
        if page is None and v.verdict != "not_fetched":
            return f"claim with unfetched source {c.url} must be 'not_fetched', got {v.verdict!r}"
        if v.verdict in ("supported", "partly_supported") and not quote_in(v.quote, texts.get(norm_url(c.url), {}).get("text", "")):
            return f"verdict {v.verdict!r} for {c.url} needs a quote that appears in the source"
    return None


def _model_sourced(inp: ModelIn, out: ModelOut, env: dict) -> str | None:
    bad = [a.name for a in out.assumptions if TBD not in a.source and not urls_in(a.source)]
    if bad:
        return f"assumption(s) without a source URL or '{TBD}': {bad[:3]}"
    return _citations_fetched([a.source for a in out.assumptions], env)


def _draft_length(inp: DraftIn, out: DraftOut, env: dict) -> str | None:
    n = len(out.text.split())
    return f"draft is {n} words, limit {inp.max_words}" if n > inp.max_words * 1.2 else None


def _design_sourced(inp: DesignBriefIn, out: DesignBriefOut, env: dict) -> str | None:
    if len(out.concepts) < min(inp.count, 3):
        return f"asked for {inp.count} concepts, got {len(out.concepts)}"
    refs = [r for c in out.concepts for r in c.inspired_by]
    bad = [r for r in refs if not urls_in(r) and TBD not in r]
    if bad:
        return f"{len(bad)} 'inspired_by' item(s) have neither a source URL nor '{TBD}': {bad[0][:100]!r}"
    if not any(urls_in(r) for r in refs):
        return "no concept is grounded in evidence of what already sells (no source URL in inspired_by)"
    return _citations_fetched(refs, env)


def _listing_rules(inp: ListingIn, out: ListingOut, env: dict) -> str | None:
    """Etsy's own limits plus the company's honesty rules for AI-made items."""
    if not out.title.strip() or len(out.title) > 140:
        return f"title must be 1-140 characters (got {len(out.title)})"
    tags = [t.strip().lower() for t in out.tags]
    if not 1 <= len(tags) <= 13 or len(set(tags)) != len(tags):
        return f"need 1-13 distinct tags (got {len(tags)})"
    long = [t for t in tags if len(t) > 20]
    if long:
        return f"tags must be at most 20 characters: {long[:3]}"
    if not out.ai_disclosure.strip() or "ai" not in out.ai_disclosure.lower():
        return "ai_disclosure must say that AI was used"
    if "handmade" in (out.title + " " + out.description).lower():
        return "don't use the word 'handmade' anywhere, not even 'not handmade': just leave it out"
    return None


def _ip_consistent(inp: IpCheckIn, out: IpCheckOut, env: dict) -> str | None:
    if out.verdict == "pass" and out.issues:
        return "verdict is pass but issues were listed"
    if out.verdict != "pass" and not out.issues:
        return f"verdict {out.verdict} needs at least one issue with a fix"
    return None


def _score_agree(a: ScoreOut, b: ScoreOut) -> bool:
    order = ["low", "medium", "high"]
    return abs(order.index(a.risk) - order.index(b.risk)) <= 1 and \
        abs(order.index(a.automation_potential) - order.index(b.automation_potential)) <= 1


# ---- prepare / run steps (plain code; defined in tasks/steps.py) --------------------

def _design_renders(inp: DesignFileIn, out: DesignFileOut, env: dict) -> str | None:
    """The SVG is safe, uses only bundled fonts, has the print area's shape, carries the exact text, and renders."""
    from ..tools import design
    if (why := design.check(out.svg, inp.product)) is not None:
        return why
    if inp.product == "mug_color" and (why := design.contrast_problem(out.svg, inp.mug_colors)) is not None:
        return why
    drawn = design.text_of(out.svg)
    # A wordmark often colours part of a word in its own tspan ("TheMile<tspan>Stone</tspan>Design"), which
    # text_of splits; #1139 failed twice that way. The letters must still appear in order.
    joined = drawn.replace(" ", "")
    missing = [w for w in design.words(inp.text) if w not in drawn and w not in joined]
    if missing:
        return f"the design must show the exact text {inp.text!r}; missing: {missing[:5]}"
    try:
        png = design.render(out.svg, inp.product)
    except ValueError as e:
        return str(e)
    env.setdefault("render", {})[out.svg] = png   # finish saves it, so it isn't rendered twice
    return None


def _steps():
    from . import steps
    return steps


# ---- registry ---------------------------------------------------------------------

@dataclass
class TaskType:
    name: str
    description: str               # shown to leads when they plan
    instructions: str              # shown to the worker
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    start_tier: str = "haiku"
    checks: list[Check] = field(default_factory=list)
    consensus: Callable[[BaseModel, BaseModel], bool] | None = None
    line: str = "workers"
    # prepare(ctx, task_id, inp) -> (extra prompt text, env additions); may raise CannotRun
    prepare: Callable[..., tuple[str, dict]] | None = None
    # runner(ctx, task_id, inp) -> output dict; replaces the model call entirely
    runner: Callable[..., dict] | None = None
    # finish(inp, output dict, env) -> output dict; adds facts code already knows (url, title, ...)
    finish: Callable[[BaseModel, dict, dict], dict] | None = None
    lists_citable: bool = False    # show the worker the URLs it may cite (tasks with a citation check)
    available: Callable[[], bool] | None = None   # hidden from leads when this returns False (e.g. no API key)

    @property
    def schema(self) -> dict:
        return strict_schema(self.output_model)

    def input_schema_hint(self) -> str:
        sch = self.input_model.model_json_schema()
        defs = sch.get("$defs", {})

        def kind(v):
            if "$ref" in v:
                d = defs[v["$ref"].split("/")[-1]]
                return "{" + ", ".join(f"{k}: {kind(x)}" for k, x in d.get("properties", {}).items()) + "}"
            if "enum" in v:
                return "one of " + " | ".join(map(str, v["enum"]))
            if "items" in v:   # show what goes in a list, e.g. claims: array of {claim, url} (#649)
                return f"array of {kind(v['items'])}"
            return v.get("type", "object")
        return ", ".join(f"{k}: {kind(v)}" for k, v in sch["properties"].items())


CATALOG: dict[str, TaskType] = {t.name: t for t in [
    TaskType(
        "web_search", "Run one web search query and return the top results (titles, URLs, snippets). No model call.",
        "", WebSearchIn, WebSearchOut, start_tier="local", line="search",
        runner=lambda *a: _steps().run_web_search(*a),
    ),
    TaskType(
        "etsy_search",
        "Search live Etsy listings through Etsy's official API: titles, prices, tags, favorite counts, and the "
        "shops' total sales and reviews, plus median price and top tags. Real marketplace data (citable). No model call. "
        "Set shop_names to check whether shop names are already taken.",
        "", EtsySearchIn, EtsySearchOut, start_tier="local",
        runner=lambda *a: _steps().run_etsy_search(*a),
        available=lambda: __import__("agentco.tools.etsy", fromlist=["configured"]).configured(),
    ),
    TaskType(
        "printify_update",
        "Update a LIVE Etsy listing's title, tags and description through Printify (owner-approved 2026-12-04), "
        "using an accepted listing_draft that passed ip_check. Only text: never images, prices, or unposted "
        "drafts. No model call.",
        "", PrintifyUpdateIn, PrintifyUpdateOut, start_tier="local",
        runner=lambda *a: _steps().run_printify_update(*a),
        available=lambda: __import__("agentco.tools.printify", fromlist=["configured"]).configured(),
    ),
    TaskType(
        "design_brief",
        "Design concepts for one niche and product, each grounded in what already sells (cites the evidence), "
        "with exact text on the item and an image prompt for original artwork.",
        "Create original design concepts for the niche. Build each on patterns that already sell (themes, styles, "
        "formats, phrasing) and cite that evidence in inspired_by. Never copy a specific design or slogan; no brands, "
        "characters, logos, sports teams, lyrics, quotes, or real people's names or likeness. Give each concept a "
        "colour palette (2-4 named colours that fit its mood); black-and-white only when that is the point of the style.",
        DesignBriefIn, DesignBriefOut, start_tier="haiku", checks=[_design_sourced], lists_citable=True,
    ),
    TaskType(
        "listing_draft",
        "Draft one Etsy listing for an approved concept: title (140 chars max), up to 13 tags (20 chars each), "
        "description, and the AI disclosure. A draft for the owner; nothing is posted.",
        "Write the listing so buyers searching these keywords find it. Be accurate about the product. Say in the "
        "description that AI was used to create the design. Never use the word 'handmade' (not even 'not handmade'). "
        "This text goes to buyers: never put '[TBD]' markers in it; leave out anything you can't support "
        "(e.g. care or dishwasher claims).",
        ListingIn, ListingOut, start_tier="haiku", checks=[_listing_rules],
    ),
    TaskType(
        "design_file",
        "Make the print-ready file for one approved concept on a white mug, a coloured mug (product 'coloured mug', "
        "with mug_colors), tee/sweatshirt or embroidered hat: an SVG (vector master) that code checks "
        "and renders to a PNG at the print size. Text and simple-graphic designs.",
        "Draw the concept as one complete SVG. Make it bold and readable at a glance from a few feet away: large "
        "text, strong contrast, 2-4 colours that suit the concept (colour makes a mug pop; plain black only when the "
        "concept is meant to be monochrome), nothing thinner than about 1% of the canvas width. Original work only: "
        "no brands, characters, logos, or real people.",
        DesignFileIn, DesignFileOut, start_tier="haiku", checks=[_design_renders],
        prepare=lambda *a: _steps().prepare_design(*a), finish=lambda *a: _steps().finish_design(*a),
    ),
    TaskType(
        "ip_check",
        "Compliance check of a concept or listing: trademarks, copyrighted phrases/characters, real people, Etsy's "
        "AI rules. Verdict pass / revise / block with fixes.",
        "Check the item for intellectual-property and policy risk: trademarked words or brand names (including "
        "common phrases that are registered trademarks), characters, logos, sports teams, song lyrics, movie/TV "
        "quotes, real people's names or likeness, and Etsy's rules for AI-made items (disclosure; not 'handmade'). "
        "If you know or suspect a phrase is a registered trademark, say 'revise' and suggest safer wording. You "
        "can't search trademark databases: that alone is not a reason to revise, because the owner looks up "
        "registrations before listing. Be specific. "
        "List only problems that need a fix: a 'pass' has an empty issues list.",
        IpCheckIn, IpCheckOut, start_tier="sonnet", checks=[_ip_consistent],
        prepare=lambda *a: _steps().prepare_ip_check(*a),
    ),
    TaskType(
        "fetch_summarize", "Fetch one web page and summarize what it actually says, with exact supporting quotes.",
        "Summarize the page below. Each key point needs a quote copied exactly from the page. Report only what the "
        "page says; if the page is a sales pitch, say so in the summary. If something the task asks about is not on "
        f"the page, add a key point saying so with the quote '{TBD}'.",
        FetchIn, FetchOut, start_tier="local", checks=[_fetch_quotes_on_page],
        prepare=lambda *a: _steps().prepare_fetch(*a),
        finish=lambda inp, data, env: _finish_fetch(inp, data, env),
    ),
    TaskType(
        "summarize", "Summarize a piece of text, optionally with a focus.",
        "Summarize the text. Only state what the text says; do not add facts.",
        SummarizeIn, SummarizeOut, start_tier="local",
    ),
    TaskType(
        "extract", "Pull named fields out of text.",
        f"Extract each requested field from the text. If the text doesn't contain it, use '{TBD}'.",
        ExtractIn, ExtractOut, start_tier="local", checks=[_extract_has_all_fields],
    ),
    TaskType(
        "brainstorm", "Generate distinct candidate ideas on a topic (no research; ideas to investigate).",
        "List distinct ideas. These are candidates to research, not claims: do not state statistics or income figures.",
        BrainstormIn, BrainstormOut, start_tier="haiku", checks=[_brainstorm_count],
    ),
    TaskType(
        "score_opportunity",
        "Score one money-making opportunity on cost, hours, time to first dollar, income, risk, automation, evidence. "
        "Pass the gathered findings (with URLs) as evidence; for Etsy API figures include the search's source_url.",
        "Score the opportunity using ONLY the evidence provided. Every evidence item must be a claim followed by "
        f"its source URL, or '{TBD}'. Etsy API figures cite the search's source_url (an openapi.etsy.com link) "
        "or a listing URL, never a task number. Only cite URLs that appear in the evidence. Put your own judgement in "
        f"'opinion', not in 'evidence'. Use '{TBD}' for any numeric field the evidence doesn't support.",
        ScoreIn, ScoreOut, start_tier="haiku", checks=[_score_sourced], lists_citable=True,
    ),
    TaskType(
        "verify_claims", "Check claims against the pages they cite: supported, partly, unsupported, or never fetched.",
        "For each claim, judge whether its cited source (shown below) supports it. 'supported' or 'partly_supported' "
        "requires an exact quote from that source. If a source is marked NOT FETCHED, the verdict must be "
        "'not_fetched'. Treat sales pitches and income boasts as unsupported unless they show real data.",
        VerifyIn, VerifyOut, start_tier="haiku", checks=[_verify_complete_and_honest],
        prepare=lambda *a: _steps().prepare_verify(*a),
    ),
    TaskType(
        "model_opportunity", "Build a simple monthly cost/revenue model for one opportunity from gathered evidence.",
        f"Build the model from the evidence only. Every assumption needs a source URL from the evidence or '{TBD}'. "
        "Give ranges, not false precision. Keep it compact: at most 12 assumptions, short values, notes under "
        "150 words (long answers get cut off and fail).",
        ModelIn, ModelOut, start_tier="haiku", checks=[_model_sourced], lists_citable=True,
    ),
    TaskType(
        "draft_text", "Draft a short piece of text from a brief.",
        "Write the text the brief asks for, within the word limit. Keep every source URL from the brief.",
        DraftIn, DraftOut, start_tier="haiku", checks=[_draft_length],
    ),
]}

# Agreement rules available to task types that opt into consensus.
AGREEMENT = {"score_opportunity": _score_agree}


def catalog_for_prompt(roles: list[Any] | None = None) -> str:
    """Task types (and, if given, which role does them) for a lead's system prompt."""
    doable = {tt for r in roles for tt in r.task_types} if roles else None   # a team sees only what it can run
    lines = [f"- {t.name}: {t.description} Input fields: {t.input_schema_hint()}" for t in CATALOG.values()
             if (t.available is None or t.available()) and (doable is None or t.name in doable)]
    if roles:
        lines.append("\nYour team (assign each task to a role that does that task type):")
        lines += [f"- {r.key}: {r.name}, {r.title}. Does: {', '.join(r.task_types)}" for r in roles]
    return "\n".join(lines)
