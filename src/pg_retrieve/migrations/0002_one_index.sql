-- One index per collection (docs/spec.md 3.8, decided 2026-12-23).

-- Which of several indexes to keep is not ours to choose: stop, and name them.
DO $$
DECLARE
    several text;
BEGIN
    SELECT string_agg(format('%s (%s)', name, names), '; ' ORDER BY name) INTO several
    FROM (
        SELECT c.name, string_agg(i.name, ', ' ORDER BY i.name) AS names
        FROM collections c JOIN indexes i ON i.collection_id = c.id
        GROUP BY c.name HAVING count(*) > 1
    ) x;
    IF several IS NOT NULL THEN
        RAISE EXCEPTION 'collections with more than one index: %. Delete the extra '
            'indexes with the previous version of pg-retrieve first', several;
    END IF;
END
$$;

ALTER TABLE collections DROP COLUMN default_index_id;
ALTER TABLE indexes DROP COLUMN name;  -- and with it UNIQUE (collection_id, name)
ALTER TABLE indexes DROP COLUMN status;
ALTER TABLE indexes ADD CONSTRAINT indexes_collection_key UNIQUE (collection_id);

-- Counts the changes of the settings, so work begun before a rebuild is discarded (3.5).
ALTER TABLE indexes ADD COLUMN revision integer NOT NULL DEFAULT 1;

-- What the queue does for a row: chunk and embed, or (false, fill "none") only rebuild
-- the lexical data of chunks that a rebuild kept (3.5, 10.3).
ALTER TABLE document_index_state ADD COLUMN server_fill boolean NOT NULL DEFAULT true;
