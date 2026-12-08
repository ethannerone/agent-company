"""Daily snapshot of the owner's Etsy shop and the intro-pricing check."""
from agentco import shop_stats
from agentco.bootstrap import open_db


class FakeEtsy:
    def __init__(self, sales=0, reviews=0, views=3):
        self.sales, self.reviews, self.views = sales, reviews, views

    def _get(self, path, params=None):
        if path.endswith("/listings/active"):
            return {"results": [{"listing_id": 1, "title": "Teacher mug", "views": self.views, "num_favorers": 1,
                                 "price": {"amount": 1995, "divisor": 100, "currency_code": "USD"}}]}
        return {"transaction_sold_count": self.sales, "review_count": self.reviews, "review_average": None,
                "listing_active_count": 1, "shop_name": "CoziestMugCo"}


def test_snapshot_and_summary_with_pricing_plan(cfg):
    conn = open_db(cfg)
    assert shop_stats.summary(conn, cfg) == ""
    cfg.shop.etsy_shop_id = 123
    assert shop_stats.snapshot(conn, cfg, FakeEtsy())
    s = shop_stats.summary(conn, cfg)
    assert "Teacher mug: $19.95, 3 views" in s and "Keep intro prices" in s
    assert s.startswith("Shop name on Etsy: CoziestMugCo.")   # 12-05: the CEO didn't know the shop was renamed
    assert shop_stats.snapshot(conn, cfg, FakeEtsy(sales=5, views=9))       # same day: replaced, not doubled
    s = shop_stats.summary(conn, cfg)
    assert s.count("Teacher mug") == 1 and "consider raising prices" in s


def test_no_shop_configured_does_nothing(cfg):
    conn = open_db(cfg)
    cfg.shop.etsy_shop_id = None
    assert shop_stats.snapshot(conn, cfg, FakeEtsy()) is False


def test_printify_cost_shows_next_to_the_listing(cfg):
    class FakePrintify:
        def shops(self):
            return [{"id": 9}]

        def products(self, shop_id):
            return [{"external": {"id": "1"}, "variants": [{"is_enabled": True, "cost": 503},
                                                           {"is_enabled": False, "cost": 100}]}]
    conn = open_db(cfg)
    cfg.shop.etsy_shop_id = 123
    shop_stats.snapshot(conn, cfg, FakeEtsy(), FakePrintify())
    assert "$19.95 (Printify cost $5.03 + shipping)" in shop_stats.summary(conn, cfg)


def test_ceo_is_told_the_shop_is_already_live(cfg):
    from agentco.agents.ceo import _shop
    conn = open_db(cfg)
    assert _shop(conn, cfg) == "Not open yet."
    cfg.shop.etsy_shop_id = 123
    shop_stats.snapshot(conn, cfg, FakeEtsy())
    s = _shop(conn, cfg)
    assert s.startswith("OPEN and live on Etsy") and "Never ask the owner whether to launch" in s


def test_every_active_department_writes_a_report():
    """Shop was woken on 12-01 without a report schedule, so the busiest department wrote no report."""
    from agentco.config import load
    cfg = load("config.example.yaml")
    assert all(d.report_cron for d in cfg.departments if d.active)


def test_owner_dropped_the_raise_plan(cfg):
    cfg.shop.raise_prices_after_sales = cfg.shop.raise_prices_after_reviews = 0
    assert "fixed by the owner" in shop_stats.pricing_check(cfg, 50, 20)


def test_listing_titles_are_unescaped(cfg):
    """12-06: Etsy returns HTML-escaped titles ("Grandma&#39;s"), which broke title comparisons."""
    class Escaped(FakeEtsy):
        def _get(self, path, params=None):
            r = super()._get(path, params)
            if path.endswith("/listings/active"):
                r["results"][0]["title"] = "Grandma&#39;s Day Off &amp; Coffee"
            return r
    conn = open_db(cfg)
    cfg.shop.etsy_shop_id = 123
    assert shop_stats.snapshot(conn, cfg, Escaped())
    assert conn.execute("SELECT title FROM shop_listing_daily").fetchone()[0] == "Grandma's Day Off & Coffee"
