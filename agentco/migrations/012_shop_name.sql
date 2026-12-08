-- 2026-12-05: the CEO asked the owner to "pick the new shop name" a day after the shop was renamed to
-- CoziestMugCo, because the daily snapshot didn't record the name.
ALTER TABLE shop_daily ADD COLUMN shop_name TEXT;
