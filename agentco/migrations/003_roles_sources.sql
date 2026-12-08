-- Named roles from the roster, and page text for citation checks.
ALTER TABLE agents ADD COLUMN role_key TEXT;
ALTER TABLE agents ADD COLUMN title TEXT;
ALTER TABLE agents ADD COLUMN personality TEXT;
ALTER TABLE sources ADD COLUMN text TEXT;
ALTER TABLE sources ADD COLUMN final_url TEXT;
CREATE UNIQUE INDEX sources_url ON sources(url);
CREATE UNIQUE INDEX agents_role_key ON agents(role_key) WHERE role_key IS NOT NULL;
