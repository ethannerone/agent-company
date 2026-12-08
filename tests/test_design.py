"""Design files: SVG checks, rendering with bundled fonts, and the design_file task end to end."""
from agentco import ladder, vault
from agentco.tasks import store
from agentco.tools import design

MUG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2475 1155"><rect width="2475" height="1155" '
       'fill="#fff"/><text x="1237" y="600" font-family="Pacifico" font-size="200" text-anchor="middle" '
       'fill="#c2185b">Best <tspan>Nana</tspan> Ever</text></svg>')


INK = MUG.replace('<rect width="2475" height="1155" fill="#fff"/>', '<rect width="10" height="10" fill="#c2185b"/>')


def test_check_rejects_unsafe_or_unprintable_svgs():
    assert design.check(INK, "mug") is None
    assert "transparent" in design.check(MUG, "mug")      # 12-03: a full background leaves a white sliver at the handle
    assert "font" in design.check(INK.replace("Pacifico", "Comic Sans MS"), "mug")
    assert "shape" in design.check(INK.replace("0 0 2475 1155", "0 0 100 100"), "mug")
    assert "image" in design.check(INK.replace("<rect", '<image href="https://x.com/a.png"/><rect'), "mug")
    assert "script" in design.check(INK.replace("<rect", "<script>alert(1)</script><rect"), "mug")
    assert "inside the file" in design.check(INK.replace("<rect", '<use href="file:///etc/passwd"/><rect'), "mug")
    assert "ENTITY" in design.check('<!DOCTYPE svg [<!ENTITY a "b">]>' + INK, "mug")
    assert "XML" in design.check("<svg", "mug")


def test_render_uses_bundled_fonts_and_catches_blank_output():
    png = design.render(MUG, "mug")
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and design._has_ink(png)
    blank = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4500 5100"></svg>'
    try:
        design.render(blank, "tee")
        raise AssertionError("blank design accepted")
    except ValueError as e:
        assert "blank" in str(e)
    assert design.text_of(MUG) == "best nana ever"


def test_background_colour_of_a_full_canvas_fill():
    assert design.background(MUG) == "#FFFFFF" and design.rgb("#1B2A4A") == "27, 42, 74"
    assert design.background(MUG.replace('fill="#fff"', 'fill="#1b2a4a"')) == "#1B2A4A"
    band = MUG.replace('width="2475" height="1155" fill="#fff"', 'y="300" width="2475" height="600" fill="#123456"')
    assert design.background(band) is None          # a band is not the background
    assert design.background('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4500 5100"></svg>') is None


def test_hat_is_embroidered_so_gradients_are_refused():
    hat = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1650 600"><text x="825" y="380" '
           'font-family="Bebas Neue" font-size="300" text-anchor="middle" fill="#1B2A4A">GIRL DAD</text></svg>')
    assert design.check(hat, "hat") is None and design._has_ink(design.render(hat, "hat"))
    grad = hat.replace("<text", '<defs><linearGradient id="g"/></defs><text')
    assert "embroidered" in design.check(grad, "hat") and design.check(grad.replace("1650 600", "4500 5100"), "tee") is None
    assert "embroidered" in design.prompt_for("hat")


def test_logo_is_a_square_design_and_maps_from_lead_wording():
    from agentco.tasks.catalog import DesignFileIn
    assert DesignFileIn(product="Etsy shop icon", concept="c").product == "logo"
    assert DesignFileIn(product="11oz mug", concept="c").product == "mug"
    assert DesignFileIn(product="mug", concept="c", mug_colors=["Burgundy"]).product == "mug_color"   # 12-05
    assert DesignFileIn(product="mug_color", concept="c").product == "mug_color"   # the key itself, as leads write it
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1500 1500"><rect width="1500" height="1500" '
           'fill="#1B2A4A"/><circle cx="750" cy="750" r="400" fill="#F2C14E"/></svg>')
    assert design.check(svg, "logo") is None and design._has_ink(design.render(svg, "logo"))


def test_art_only_design_pairs_with_the_listing_that_names_it():
    """Owner 2026-12-03: mugs can be art with no words; such a listing names its design as #id."""
    from agentco.agents import lead
    assert lead._matches('{"concept": "Floral wrap for design #123"}', "", 123)
    assert not lead._matches('{"concept": "design #1234"}', "", 123)
    assert lead._matches('{"concept": "Best Nana Ever mug"}', "Best Nana Ever", None)
    assert not lead._matches('{"concept": "anything"}', "", None)
    both = '{"concept": "design #1068 or #1086"}'          # a redo's listing names both files
    assert lead._matches(both, "", 1068) and lead._matches(both, "", 1086) and not lead._matches(both, "", 1087)


def test_wordmark_split_across_coloured_tspans_still_shows_the_name():
    """#1139: 'Example<tspan>Shop</tspan>Co' was refused as missing 'exampleshopco'."""
    from agentco.tasks.catalog import DesignFileIn, DesignFileOut, _design_renders
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1500 1500"><text x="750" y="750" '
           'font-family="Pacifico" font-size="120" text-anchor="middle" fill="#1B2A4A">Example'
           '<tspan fill="#8E1B4A">Shop</tspan>Co</text></svg>')
    inp = DesignFileIn(product="logo", concept="c", text="ExampleShopCo")
    out = DesignFileOut.model_construct(svg=svg)
    assert "exact text" not in (_design_renders(inp, out, {}) or "")
    inp2 = DesignFileIn(product="logo", concept="c", text="MugMoodShop")
    assert "exact text" in _design_renders(inp2, out, {})


def test_coloured_mug_checks_the_ink_against_each_mug_colour():
    """Owner 2026-12-04: coloured mugs (blueprint 10725). Navy ink on a navy mug vanishes; cream reads."""
    from agentco.tasks.catalog import DesignFileIn, DesignFileOut, _design_renders
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4725 1725"><g fill="#F5E6C8"><text x="2362" '
           'y="900" font-family="Pacifico" font-size="300" text-anchor="middle">Cozy <tspan fill="#E8B04A">Season'
           '</tspan></text></g><circle cx="600" cy="860" r="200" fill="#E8B04A"/></svg>')
    inp = DesignFileIn(product="coloured mug", concept="c", text="Cozy Season", mug_colors=["navy blue", "black"])
    assert inp.product == "mug_color" and inp.mug_colors == ["Navy Blue", "Black"]
    assert _design_renders(inp, DesignFileOut.model_construct(svg=svg), {}) is None
    on_almond = DesignFileIn(product="coloured mug", concept="c", text="Cozy Season", mug_colors=["Almond"])
    why = _design_renders(on_almond, DesignFileOut.model_construct(svg=svg), {})
    assert "stand out" in why and "text #F5E6C8 on the Almond mug" in why
    assert "mug_colors" in _design_renders(DesignFileIn(product="coloured mug", concept="c", text="Cozy Season"),
                                           DesignFileOut.model_construct(svg=svg), {})
    assert DesignFileIn(product="11oz mug", concept="c").product == "mug"


def test_coloured_mug_draft_enables_its_colours_with_no_background():
    from agentco.config import PrintifyTemplate
    from agentco.tools import printify
    tpl = PrintifyTemplate(blueprint_id=10725, print_provider_id=99, variant_id=399488, price_usd=16.99,
                           variants={"Black": 399488, "Navy Blue": 399498})
    body = printify.draft_body(tpl, "t", "d", ["a"], "up1", "#ffffff", ["Navy Blue", "Black"])
    assert [v["id"] for v in body["variants"]] == [399498, 399488] and body["variants"][0]["price"] == 1699
    assert body["print_areas"][0]["variant_ids"] == [399498, 399488] and "background" not in body["print_areas"][0]
    white = PrintifyTemplate(blueprint_id=478, print_provider_id=99, variant_id=65216, price_usd=14.99)
    assert printify.draft_body(white, "t", "d", [], "up1", "#ffffff")["print_areas"][0]["background"] == "#ffffff"


def test_preview_can_show_the_ink_on_the_mug_colour():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4725 1725"><circle cx="2362" cy="862" r="300" '
           'fill="#F5E6C8"/></svg>')
    assert design.preview(svg, "mug_color", 300) != design.preview(svg, "mug_color", 300, on="#1F2A44")


def test_no_words_design_pairs_with_the_listing_named_like_its_concept():
    """#1474: designs and listings queued in one round can't name each other's ids, so no drafts were made."""
    from agentco.agents import lead
    listing = '{"concept": "Burgundy Row of Hearts: a minimalist row of six cream hearts on a Burgundy mug"}'
    assert lead._matches(listing, "", 1585, "Burgundy Row of Hearts. Re-fit design #1510 to the coloured mug")
    assert not lead._matches(listing, "", 1585, "Navy and Gold Moon Phases: gold moons")
    assert not lead._matches(listing, "", 1585, "Hearts: short")          # too short to be a name
    snow = '{"concept": "Snowflake Constellation: text-free coloured mug in Forest Green"}'
    assert lead._matches(snow, "", 1602, "Snowflake Constellation on Forest Green: six to eight snowflakes")
    assert not lead._matches(listing, "Best Nana Ever", 1585, "Burgundy Row of Hearts: x")  # worded designs use text
