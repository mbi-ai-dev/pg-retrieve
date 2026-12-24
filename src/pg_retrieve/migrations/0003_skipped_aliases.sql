-- Aliases derived from metadata that a document was stored without, because another
-- document of the collection held them (docs/spec.md 7.4). When the holder loses one, it
-- goes to the first document here.
CREATE TABLE skipped_aliases (
    document_id    bigint NOT NULL REFERENCES documents ON DELETE CASCADE,
    collection_id  bigint NOT NULL REFERENCES collections ON DELETE CASCADE,
    scheme         text NOT NULL,
    value          text NOT NULL,
    PRIMARY KEY (document_id, scheme, value)
);
CREATE INDEX skipped_aliases_lookup ON skipped_aliases (collection_id, scheme, value);
