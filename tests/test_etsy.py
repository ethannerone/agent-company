"""Etsy official API tool: auth header, parsing, rate-limit retry, sources for citation, hidden without a key."""
import threading

import httpx
import pytest

from agentco.tasks.catalog import CATALOG, catalog_for_prompt
from agentco.tools import etsy

LISTINGS = {"count": 2, "results": [
    {"listing_id": 1, "title": "Funny Cat Mug", "url": "https://www.etsy.com/listing/1/funny-cat-mug?ref=x",
     "price": {"amount": 1899, "divisor": 100, "currency_code": "USD"}, "tags": ["cat mug", "funny"],
     "num_favorers": 120, "shop_id": 77},
    {"listing_id": 2, "title": "Cat Lover Mug", "url": "https://www.etsy.com/listing/2/cat-lover-mug",
     "price": {"amount": 2299, "divisor": 100, "currency_code": "USD"}, "tags": ["cat mug"],
     "num_favorers": 40, "shop_id": 77}]}
SHOP = {"shop_name": "MugCo", "transaction_sold_count": 5400, "review_count": 800, "review_average": 4.9}


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("ETSY_API_KEY", "kstr")
    monkeypatch.setenv("ETSY_SHARED_SECRET", "sec")


def _client(handler):
    return etsy.EtsyClient(client=httpx.Client(transport=httpx.MockTransport(handler),
                                                headers={"x-api-key": "kstr:sec"}), sleep=lambda s: None)


def test_search_parses_listings_and_shop(keys):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if req.url.path.endswith("/listings/active"):
            return httpx.Response(200, json=LISTINGS)
        return httpx.Response(200, json=SHOP)

    c = _client(handler)
    ls, raw = c.search("cat mug", 2)
    assert seen[0].headers["x-api-key"] == "kstr:sec" and seen[0].url.params["keywords"] == "cat mug"
    assert ls[0].price == 18.99 and ls[0].favorites == 120 and ls[0].url == "https://www.etsy.com/listing/1/funny-cat-mug"
    assert c.shop(77) == {"shop_name": "MugCo", "sales": 5400, "reviews": 800, "rating": 4.9}
    s = etsy.summarize(ls)
    assert s["median_price"] == 20.99 and s["top_tags"][0] == "cat mug (2)"


def test_rate_limit_is_retried_once_then_fails(keys):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "1"})

    with pytest.raises(etsy.EtsyError, match="429"):
        _client(handler).search("x")
    assert len(calls) == 2


def test_unconfigured_is_a_clean_error_and_hidden_from_leads(monkeypatch):
    monkeypatch.delenv("ETSY_API_KEY", raising=False)
    with pytest.raises(etsy.EtsyError, match="not configured"):
        etsy.EtsyClient()
    assert "etsy_search" not in catalog_for_prompt()
    monkeypatch.setenv("ETSY_API_KEY", "k")
    monkeypatch.setenv("ETSY_SHARED_SECRET", "s")
    assert "etsy_search" in catalog_for_prompt()


def test_etsy_search_task_stores_citable_sources(keys, conn, cfg):
    from agentco.dispatcher import Context
    from agentco.ladder import run_task
    from agentco.tasks import store
    from agentco.tools import sources

    def handler(req):
        return httpx.Response(200, json=LISTINGS if req.url.path.endswith("/listings/active") else SHOP)

    mid = store.create(conn, store.dept_id(conn, "research"), "mission", {"mission": "mugs"})
    tid = store.create(conn, store.dept_id(conn, "research"), "etsy_search", {"keywords": "cat mug"}, parent_id=mid)
    ctx = Context(cfg, conn, {}, threading.Lock(), {"etsy": _client(handler)})
    r = run_task(ctx, tid)
    assert r.status == "done" and r.output["results"][0]["shop_sales"] == 5400
    known = sources.known_sources(conn, mid)
    assert sources.norm_url("https://www.etsy.com/listing/1/funny-cat-mug") in known
    assert "Favorites: 120" in sources.text_of(conn, known[sources.norm_url("https://www.etsy.com/listing/1/funny-cat-mug")])
    assert conn.execute("SELECT COUNT(*) n FROM ledger").fetchone()["n"] == 0  # free: no paid call


def test_requests_are_spaced_to_stay_under_5_per_second():
    import time
    waits = []
    etsy._last_call[0] = time.monotonic()
    etsy._pace(sleep=waits.append)
    assert waits and 0 < waits[0] <= etsy.MIN_INTERVAL


def test_summary_prices_use_one_currency():
    mk = lambda p, c: etsy.Listing(listing_id=1, title="t", url="u", price=p, currency=c, favorites=0, tags=[], shop_id=1)
    s = etsy.summarize([mk(16.0, "USD"), mk(51.0, "AUD"), mk(20.0, "USD")])
    assert s["price_currency"] == "USD" and s["median_price"] == 18.0 and s["price_range"] == [16.0, 20.0]
    assert s["prices_in_other_currencies"] == 1


def test_etsy_search_reports_whether_shop_names_are_taken(keys, conn, cfg):
    """2026-12-04: the rename shortlist said MugMoodShop was free (0 listings) but the shop name was taken."""
    from agentco.dispatcher import Context
    from agentco.ladder import run_task
    from agentco.tasks import store

    def handler(req):
        if req.url.path.endswith("/listings/active"):
            return httpx.Response(200, json={"count": 0, "results": []})
        if req.url.path.endswith("/shops"):
            found = {"MugMoodShop": ["MugMoodShop", "MugMoodShopCo"], "MugHarbor": ["MugHarborArt"]}
            return httpx.Response(200, json={"results": [{"shop_name": n} for n in found[req.url.params["shop_name"]]]})
        return httpx.Response(200, json=SHOP)

    mid = store.create(conn, store.dept_id(conn, "shop"), "mission", {"mission": "rename"})
    tid = store.create(conn, store.dept_id(conn, "shop"), "etsy_search",
                       {"keywords": "mug shop", "shop_names": ["MugMoodShop", "MugHarbor"]}, parent_id=mid)
    r = run_task(Context(cfg, conn, {}, threading.Lock(), {"etsy": _client(handler)}), tid)
    assert r.status == "done"
    assert r.output["shop_names"]["MugMoodShop"] == {"taken": True, "similar": ["MugMoodShopCo"]}
    assert r.output["shop_names"]["MugHarbor"] == {"taken": False, "similar": ["MugHarborArt"]}
    assert r.output["source_url"].startswith("https://") and "keywords=" in r.output["source_url"]   # #1546: citable
