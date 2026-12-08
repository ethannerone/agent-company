"""Printify's official API, with the owner's personal access token (PRINTIFY_API_TOKEN in .env).

Owner decisions 2026-12-01: the company may READ (shops, products, costs, orders), UPLOAD approved design
images to the media library, and CREATE DRAFT products from them. Drafts are always left unpublished: the
owner reviews and publishes. It never creates, submits or changes orders; this client has no order methods.

Owner decision 2026-12-04: the company may also UPDATE THE TEXT (title, description, tags) of products that are
already live on Etsy and push only that text to the listing (`update_listing_text`). It never publishes a draft
(a product not yet on Etsy), and never pushes images, prices or variants.
"""
from __future__ import annotations

import base64
import os

import httpx

BASE = "https://api.printify.com/v1/"


class PrintifyError(RuntimeError):
    pass


def configured() -> bool:
    return bool(os.environ.get("PRINTIFY_API_TOKEN", "").strip())


class PrintifyClient:
    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(base_url=BASE, timeout=30, headers={
            "Authorization": f"Bearer {os.environ.get('PRINTIFY_API_TOKEN', '').strip()}",
            "User-Agent": "agentco/1.0"})

    def _req(self, method: str, path: str, **kw):
        try:
            r = self.client.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise PrintifyError(f"{type(e).__name__}: {e}") from e
        if r.status_code == 403:
            raise PrintifyError(f"403 on {path}: the token lacks the scope for this (uploads need uploads.write)")
        if r.status_code >= 400:
            raise PrintifyError(f"HTTP {r.status_code} on {path}: {r.text[:200]}")
        return r.json()

    def shops(self) -> list[dict]:
        return self._req("GET", "shops.json")

    def products(self, shop_id: int) -> list[dict]:
        out, page = [], 1
        while True:
            d = self._req("GET", f"shops/{shop_id}/products.json", params={"limit": 50, "page": page})
            out += d.get("data", [])
            if page >= (d.get("last_page") or 1):
                return out
            page += 1

    def upload_image(self, file_name: str, png: bytes) -> dict:
        """To the media library only (POST uploads/images.json, base64 body; our PNGs are well under 5MB)."""
        return self._req("POST", "uploads/images.json",
                         json={"file_name": file_name, "contents": base64.b64encode(png).decode()})


    def create_draft_product(self, shop_id: int, body: dict) -> dict:
        """POST shops/{id}/products.json. A new Printify product is a draft until someone calls the publish
        endpoint, which this client deliberately doesn't have."""
        return self._req("POST", f"shops/{shop_id}/products.json", json=body)

    def update_listing_text(self, shop_id: int, product: dict, title: str, description: str,
                            tags: list[str]) -> None:
        """Owner 2026-12-04: rewrite a LIVE listing's title, description and tags, and push only those to Etsy.
        `product` is the product as listed by `products()`; one that isn't on Etsy yet is refused, so this can
        never publish a draft."""
        if not str((product.get("external") or {}).get("id") or "").isdigit():
            raise PrintifyError(f"product {product.get('id')} is not live on Etsy; drafts are published by the owner")
        pid = product["id"]
        self._req("PUT", f"shops/{shop_id}/products/{pid}.json",
                  json={"title": title[:140], "description": description, "tags": tags[:13]})
        self._req("POST", f"shops/{shop_id}/products/{pid}/publish.json",
                  json={"title": True, "description": True, "tags": True, "images": False, "variants": False,
                        "keyFeatures": False, "shipping_template": False})

    def etsy_shop_id(self) -> int | None:
        """The Printify shop connected to Etsy."""
        return next((s["id"] for s in self.shops() if s.get("sales_channel") == "etsy"), None)


def draft_body(template, title: str, description: str, tags: list[str], upload_id: str, background: str,
               colors: list[str] | None = None) -> dict:
    """A product with the design centred at full width. One enabled variant, or with a colour template one per
    design colour (buyers pick). A single-colour product's print area gets the design's own background colour,
    so any gap prints in the same colour; a coloured mug gets none, so the mug colour shows through."""
    ids = [template.variants[c] for c in (colors or []) if c in template.variants] if template.variants else []
    area = {"variant_ids": ids or [template.variant_id],
            "placeholders": [{"position": template.position,
                              "images": [{"id": upload_id, "x": 0.5, "y": 0.5, "scale": 1, "angle": 0}]}]}
    if not template.variants:
        area["background"] = background
    return {"title": title[:140], "description": description, "tags": tags[:13],
            "blueprint_id": template.blueprint_id, "print_provider_id": template.print_provider_id,
            "variants": [{"id": v, "price": round(template.price_usd * 100), "is_enabled": True}
                         for v in ids or [template.variant_id]],
            "print_areas": [area]}


def costs_by_etsy_listing(client: PrintifyClient) -> dict[int, float]:
    """Etsy listing id -> lowest enabled variant cost in dollars, for products published to Etsy."""
    out: dict[int, float] = {}
    for shop in client.shops():
        for p in client.products(shop["id"]):
            ext = (p.get("external") or {}).get("id")
            costs = [v["cost"] / 100 for v in p.get("variants", []) if v.get("is_enabled") and v.get("cost")]
            if ext and str(ext).isdigit() and costs:
                out[int(ext)] = min(costs)
    return out
