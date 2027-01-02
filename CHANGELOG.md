## v0.10.0 (2027-01-02)

### Feat

- keep every name in a formula and let more spellings of a symbol meet

## v0.9.1 (2027-01-02)

### Fix

- read a section whose number is sent in a list

## v0.9.0 (2027-01-01)

### Feat

- send instructions on a collection only to its readers

### Fix

- describe the filter syntax in the MCP tools

## v0.8.0 (2027-01-01)

### BREAKING CHANGE

- `index.defaults.embedding`, `.normaliser`, `.lexicon` and
`.lexical_backend` are now `index.*`, and the lexicon names an exact version;
the service refuses to start with the old keys. `index:rebuild` takes `vectors`
instead of these four fields. Collections have no lexicons of their own. The
ranks of `explain` no longer name a collection.

### Feat

- rank several collections together

### Fix

- start with opentelemetry-sdk 1.46, which has no LoggingHandler

## v0.7.1 (2027-01-01)

### Fix

- pause indexing after HTTP 429 instead of using up attempts
- accept section numbers sent as numbers

## v0.7.0 (2026-12-31)

### Feat

- let searches go before indexing at the model endpoint

## v0.6.0 (2026-12-31)

### Feat

- report the settings of the readable collections in /info

### Fix

- limit what aliases in YAML frontmatter may repeat

## v0.5.2 (2026-12-31)

### Fix

- let embed-check compare on an index with an older chunker

## v0.5.1 (2026-12-31)

### Fix

- keep the change feed, sign-in and deletions right under concurrency
- answer malformed input with 422 or a warning instead of 500
- keep searches working during rebuilds and replaced chunks

## v0.5.0 (2026-12-26)

### Feat

- limit restricted text by caller
- add the full_text token property

### Fix

- keep chunks in step with their document and chunker version
- hold one database connection at a time and commit before answering

## v0.4.2 (2026-12-24)

### Fix

- keep every chunk within max_chars and drop table padding

## v0.4.1 (2026-12-24)

### Perf

- use the text index for a lexical search without a filter

## v0.4.0 (2026-12-24)

### BREAKING CHANGE

- every endpoint but /health, /ready and the MCP endpoint is now
under /v1. The Python client and the commands add it themselves:
PG_RETRIEVE_URL stays the service's address, without the version. For
`pg-retrieve mcp` only its scheme and host count, and --path is the full path.
- /ui/me and /ui/config are gone, and so are the issuer settings
ui_client_id and ui_scopes. A configuration that still has them is refused.
- the routes under /collections/{c}/indexes, the default-index
route, the `index` parameter of search and reading, and the index argument of
`fill` and `embed-check` are gone. Migration 0002 refuses a database with more
than one index in a collection: delete the extra ones with 0.3 first.

### Feat

- store a document without a derived alias that another one holds
- serve the HTTP API under /v1, after an optional prefix
- remove the /ui/me page
- one index per collection, changed by index:rebuild

## v0.3.1 (2026-12-24)

### Fix

- shorten embedding inputs over the model's limit

## v0.3.0 (2026-12-21)

### Feat

- accept unknown stretches in the pages map

## v0.2.1 (2026-12-18)

### Fix

- use a schema name PostgreSQL can create

## v0.2.0 (2026-12-06)

### Feat

- embedding compatibility check, pg-retrieve embed-check
- {title} placeholder in an embedding model's document prefix
- GPU embedding worker, pg-retrieve fill

## v0.1.0 (2026-12-05)

### Feat

- container image
- the /ui/me page with PKCE sign-in
- ldap and authentik group lookups
- OIDC bearer tokens with sign-in and claim groups
- search stage spans, GenAI model spans and traceparent to the model endpoint
- person name filters and trace context from the stdio proxy
- generic ingest CLI and client library
- BM25 statistics and the bm25 ranker in SQL
- query expansion, rerank, leg weights and the protected original
- MCP document resources and the stdio client
- MCP reading tools and their HTTP endpoints
- MCP server with the search tool
- fusion and POST /search
- search scope, filters and the lexical and vector legs
- physics normaliser with symbol tokens indexed unstemmed
- openai embedding backend with start-up checks
- indexes, server-side chunking, chunk batches and the embedding queue
- chunk Markdown with the length and section strategies
- store lexicons and profiles and choose a profile per collection
- write, read, delete and synchronise documents
- authenticate with pg-retrieve tokens and enforce per-collection grants
- add the HTTP service with health, readiness, info and tracing
- load the configuration from defaults, YAML and overrides
- add the core schema and the migration runner

### Fix

- smoke test the image with docker in CI
- diff resends failed documents and a re-post retries them
- check every chunker option and raise ChunkerError
- join short text to block pieces and take heading paths after stacked headings
- chunker edge cases from review

### Refactor

- drop the local model backend from the configuration
- rename the document licence field to rights
