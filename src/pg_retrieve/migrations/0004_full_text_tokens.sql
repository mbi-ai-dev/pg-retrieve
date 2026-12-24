-- Tokens that may read restricted text in full (docs/spec.md 1.13). Set when a service
-- administrator creates the token, never changed.
ALTER TABLE tokens ADD COLUMN full_text boolean NOT NULL DEFAULT false;
