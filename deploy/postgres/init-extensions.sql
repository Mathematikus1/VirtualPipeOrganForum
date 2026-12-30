-- Automatically enable required PostgreSQL extensions on fresh database init.
-- Used by Virtual Pipe Organ for accent-insensitive and trigram catalog search.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;
