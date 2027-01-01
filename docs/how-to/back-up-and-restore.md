# Back up and restore a pg-retrieve database

All state of the service is in one database schema, `retrieve` unless `database.schema`
says otherwise. PostgreSQL's own tools are the backup. The reasons are in
[`docs/spec.md`](../spec.md), section 3.7.

You need:

- `pg_dump`, `pg_restore` and `psql`, not older than the database server, and
  `pg_restore` not older than the `pg_dump` that made the file;
- the libpq variables of the service's database user: `PGHOST`, `PGPORT`, `PGUSER`,
  `PGPASSWORD` or a password file;
- to restore: a second, empty database.

In the examples the live database is `live` and the restored one is `copy`. Check
`PGHOST` and the database name before each command; a shell may still hold the values of
another instance.

## Back up

The service can keep running. The dump is a consistent snapshot of the moment it starts.

```bash
umask 077
pg_dump --dbname=live --format=custom --schema=retrieve \
        --file=pg-retrieve-$(date +%Y%m%d-%H%M).dump
```

- **Keep the file as safe as the database.** It contains the full text of all documents,
  restricted ones included, names and email addresses, and the hashes of the tokens.
- **Save the service's configuration too.** It is not in the dump. Without a model entry
  that has the fingerprint stored in the index, the copy has no vector search.

Check that the file is readable:

```bash
pg_restore --list pg-retrieve-20261231-1800.dump | head
```

That shows only that the file is complete enough to be read. To know that a backup is
good, restore it once.

## Restore into a second database

Never restore over the live database: documents, grants and tokens would all go back to
the time of the dump.

1. Create the database, owned by the service's user, and the two extensions. A dump of one
   schema does not contain them, and without them the restore stops with
   `type "public.halfvec" does not exist`. Creating `vector` may need an administrator.

   ```bash
   createdb --owner=<service user> copy
   psql --dbname=copy -c 'CREATE EXTENSION vector' -c 'CREATE EXTENSION btree_gin'
   ```

2. Restore as the service's user. Most of the time goes into building the vector search
   indexes; `--jobs` builds several at once.

   ```bash
   pg_restore --dbname=copy --no-owner --no-privileges --exit-on-error --jobs=4 \
              pg-retrieve-20261231-1800.dump
   psql --dbname=copy -c 'ANALYZE'
   ```

   As an ordinary user, `ANALYZE` warns that it skips some system tables. That is harmless.

3. Compare the schema with the pg-retrieve version you want to run on it.

   ```bash
   PGDATABASE=copy pg-retrieve migrate --check
   ```

   `current` means that nothing is to be done. If migrations are pending, run
   `pg-retrieve migrate`. If the database is newer than the program, use a newer
   pg-retrieve.

4. **Decide about the tokens before you open the copy to anyone.** It accepts every token
   that was valid at the time of the dump, also those revoked since. For a copy that only
   you use, revoke them all and create a new one:

   ```bash
   psql --dbname=copy -c 'UPDATE retrieve.tokens SET revoked_at = now() WHERE revoked_at IS NULL'
   PGDATABASE=copy pg-retrieve auth token create <administrator> --label copy --days 7
   ```

   This concerns pg-retrieve's own tokens. If the configuration also has an `oidc`
   provider, users can still sign in through it.

## Check the copy

Start a second instance on it, with the configuration of the live service and another port:

```bash
PGDATABASE=copy PGR_SERVER__PORT=8081 pg-retrieve serve
```

Then compare the two:

- `GET /v1/collections/<name>/index` has the same number of documents per state;
- `GET /v1/info` has the same `config_hash`;
- the same `POST /v1/search` returns the same chunks.

Finished documents are not embedded again. Documents that were still waiting at the time
of the dump are: the copy continues with them and calls the model endpoint.

## Go back to a backup

1. Restore into a second database as above, but keep the tokens. Revoke those again that
   were revoked after the dump.
2. Bring the documents up to date: run your ingestion against the copy. It asks
   `POST /v1/collections/<name>/diff` which documents are missing or different and sends
   only those. Documents deleted since the backup are there again, until you prune them.
3. Repeat changes of grants, tokens and collections made since the backup. Nothing carries
   them over.
4. Point the service at the restored database (`PGDATABASE`) and restart it.
5. Keep the old database until the new one has proved itself. Going back means pointing the
   service at the old one again.

Changing the chunker of a large collection without a gap works the same way: rebuild the
collection on the copy between steps 1 and 2, then switch. So does changing the embedding
model, which is the same for all collections: start the instance on the copy with the new
model in its configuration, and rebuild every collection there.

## Remove the copy

A copy that is no longer needed is a second place where confidential text can leak. Stop
the second instance, check the name twice, then:

```bash
dropdb --interactive copy
```

## What was tested

On 2026-12-31 with pg-retrieve 0.7.0, PostgreSQL 17.10, pgvector 0.8.2 and the client tools
18.7, on a small made-up collection: the backup while the service ran, the restore, also
without the extensions, `migrate --check`, revoking the tokens, the comparison and the
`diff`. The copy had the same documents and chunks, returned the same chunks for the same
search, and changes on it left the live database alone. Not tested: how long a large
collection takes, a dump of an older schema version, and the switch in production.
