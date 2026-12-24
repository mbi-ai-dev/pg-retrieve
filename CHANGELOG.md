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
