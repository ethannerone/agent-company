"""Etsy's official Open API v3: read-only search of public listings (no OAuth, no account actions).

Auth: every request sends `x-api-key: <keystring>:<shared_secret>` (ETSY_API_KEY, ETSY_SHARED_SECRET
in .env). This is the sanctioned way to read Etsy data; the website itself refuses bots, and we
never route around that. Rate limits are per key: a 429 carries `retry-after`, which we honour once.

Field names are read defensively (`.get`) because the API reference couldn't be fetched when this
was written; `cli etsy-test` prints a raw listing so the names can be confirmed on the first live call.
"""
from __future__ import annotations

import os
import statistics
import threading
import time
from collections import Counter
from dataclasses import dataclass

import httpx

BASE = "https://openapi.etsy.com/v3/application"
MIN_INTERVAL = 0.25          # <= 4 requests/second across all tasks (the owner's key allows 5 QPS, 5k/day)
_pace_lock = threading.Lock()
_last_call = [0.0]


def _pace(sleep=time.sleep) -> None:
    """Shared spacing between Etsy requests, so parallel tasks can't burst past the per-second limit."""
    with _pace_lock:
        wait = _last_call[0] + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            sleep(wait)
        _last_call[0] = time.monotonic()


class EtsyError(RuntimeError):
    pass


def configured() -> bool:
    return bool(os.environ.get("ETSY_API_KEY", "").strip() and os.environ.get("ETSY_SHARED_SECRET", "").strip())


@dataclass
class Listing:
    listing_id: int
    title: str
    url: str
    price: float | None
    currency: str
    tags: list[str]
    favorites: int | None
    shop_id: int | None


def _price(p) -> tuple[float | None, str]:
    if isinstance(p, dict) and p.get("amount") is not None and p.get("divisor"):
        return round(p["amount"] / p["divisor"], 2), p.get("currency_code", "")
    return None, ""


class EtsyClient:
    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        key, secret = os.environ.get("ETSY_API_KEY", "").strip(), os.environ.get("ETSY_SHARED_SECRET", "").strip()
        if not (key and secret):
            raise EtsyError("Etsy API not configured (ETSY_API_KEY and ETSY_SHARED_SECRET in .env)")
        self.client = client or httpx.Client(timeout=20, headers={"x-api-key": f"{key}:{secret}"})
        self.sleep = sleep

    def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(2):
            _pace(self.sleep)
            try:
                r = self.client.get(f"{BASE}{path}", params=params)
            except httpx.HTTPError as e:
                raise EtsyError(f"Etsy API request failed: {e}") from e
            if r.status_code == 429 and attempt == 0:
                wait = min(10.0, float(r.headers.get("retry-after", "2") or 2))
                self.sleep(wait)
                continue
            if r.status_code != 200:
                raise EtsyError(f"Etsy API HTTP {r.status_code}: {r.text[:200]}")
            return r.json()
        raise EtsyError("Etsy API rate limit (429) persisted")

    def search(self, keywords: str, limit: int = 25, sort_on: str = "score") -> tuple[list[Listing], list[dict]]:
        data = self._get("/listings/active", {"keywords": keywords, "limit": max(1, min(limit, 100)),
                                              "sort_on": sort_on, "sort_order": "desc"})
        raw = data.get("results", []) if isinstance(data, dict) else []
        out = []
        for r in raw:
            price, cur = _price(r.get("price"))
            out.append(Listing(listing_id=r.get("listing_id"), title=(r.get("title") or "").strip(),
                               url=(r.get("url") or "").split("?")[0], price=price, currency=cur,
                               tags=list(r.get("tags") or []), favorites=r.get("num_favorers"),
                               shop_id=r.get("shop_id")))
        return out, raw

    def shops_named(self, name: str) -> list[str]:
        """Shop names Etsy returns for a name lookup (exact and close matches)."""
        d = self._get("/shops", {"shop_name": name, "limit": 25})
        return [r.get("shop_name", "") for r in (d.get("results", []) if isinstance(d, dict) else [])]

    def shop(self, shop_id: int) -> dict:
        d = self._get(f"/shops/{shop_id}")
        return {"shop_name": d.get("shop_name", ""), "sales": d.get("transaction_sold_count"),
                "reviews": d.get("review_count"), "rating": d.get("review_average")}


def summarize(listings: list[Listing]) -> dict:
    """Figures code computes, so no model has to do arithmetic on them."""
    # Prices only in the most common currency: a median of USD and AUD figures means nothing.
    cur = Counter(x.currency for x in listings if x.price is not None).most_common(1)
    cur = cur[0][0] if cur else ""
    prices = [x.price for x in listings if x.price is not None and x.currency == cur]
    favs = [x.favorites for x in listings if x.favorites is not None]
    tags = Counter(t.lower() for x in listings for t in x.tags)
    return {"listings": len(listings),
            "price_currency": cur,
            "prices_in_other_currencies": sum(x.price is not None and x.currency != cur for x in listings),
            "median_price": round(statistics.median(prices), 2) if prices else None,
            "price_range": [min(prices), max(prices)] if prices else None,
            "median_favorites": statistics.median(favs) if favs else None,
            "top_tags": [f"{t} ({n})" for t, n in tags.most_common(15)]}
