"""Regressions from the first Shop missions (#602/#603, 2026-12-01)."""
from agentco.schemas import strict_schema
from agentco.tasks.catalog import CATALOG, DesignFileIn, ListingOut


def test_a_field_named_title_stays_in_the_schema():
    sch = strict_schema(ListingOut)
    assert "title" in sch["properties"] and "title" in sch["required"]
    assert "title" not in sch                      # pydantic's own metadata title is still dropped


def test_design_product_accepts_plain_words_and_the_lead_sees_the_choices():
    assert DesignFileIn(product="11oz ceramic mug wrap", concept="c").product == "mug"
    assert DesignFileIn(product="Gildan 5000 T-shirt", concept="c").product == "tee"
    assert DesignFileIn(product="crewneck sweatshirt", concept="c").product == "tee"
    assert DesignFileIn(product="embroidered dad hat", concept="c").product == "hat"
    assert "product: one of mug | mug_color | tee" in CATALOG["design_file"].input_schema_hint()


def test_listing_drops_tags_etsy_would_refuse():
    out = ListingOut(title="t", tags=["retirement party gift", "nana mug", "Nana Mug"] + [f"t{i}" for i in range(15)],
                     description="d", ai_disclosure="AI was used")
    assert "retirement party gift" not in out.tags and out.tags[0] == "nana mug" and len(out.tags) == 13


def test_input_hint_shows_what_goes_inside_a_list():
    assert "claims: array of {claim: string, url: string}" in CATALOG["verify_claims"].input_schema_hint()
