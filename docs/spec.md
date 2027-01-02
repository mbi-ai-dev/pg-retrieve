# pg-retrieve specification

Status: in progress. This is the core: the hybrid search service, deployable on its own.
Sections written so far: collections and access control (1), the lexical normaliser (2),
the index of a collection (3), MCP server (4), figures, tables and equations in the chunker (5), lexical
backends (6), metadata, profiles and aliases (7), extensions and companion packages (8),
documents and chunks (9), ingest (10), the HTTP API (11), the chunker (12), the search
pipeline (13) and configuration (14), with the scientific profile in appendix A.
Each component gets its section here before implementation.

The wiki layer (typed links with attributes, document elements, embeds, agent editing
tools) is not part of this repository. It is the separate package pg-retrieve-wiki, which builds
on the public contract in section 8. Nothing in this document depends on it, so the
service can be deployed as plain hybrid search.

## 1. Collections and access control

### 1.1 Goals

- Several groups of users share one service. The first case is several experiments,
  each with its own documents, but the mechanism is generic.
- Documents live in collections. A user who has no right on a collection must not learn
  that it exists.
- Rights are read-only or read-write per collection. Bulk operations such as
  re-embedding are reserved for administrators.
- Authentication is pluggable: tokens issued by pg-retrieve always work, and an identity
  provider (CERN SSO, Authentik, any OIDC issuer) can be plugged in.
- Group membership is pluggable too, so CERN e-groups, Authentik groups or a static
  list can drive the same grants.
- A standalone deployment needs nothing but pg-retrieve itself: a minimal built-in
  interface lets an administrator create users and lets each user get their own tokens.

### 1.2 Concepts

- **Principal.** A user or a service account. Identified by a stable `subject` string
  (OIDC `sub`, or a name chosen at creation for local principals). Has a display name
  and an optional email.
- **Group.** A named set of principals, resolved by the group provider. Names are
  namespaced by provider to avoid collisions, for example `egroup:delphi-members`,
  `authentik:lep-archive`, `local:admins`.
- **Collection.** A named set of documents. Names are hierarchical with `/`, for
  example `delphi/notes`, `delphi/theses`, `aleph/papers`. A collection carries a
  description (shown to agents) and exactly one index (section 3), which holds the
  chunker, embedding model and normaliser settings.
- **Role.** One of `read`, `write`, `admin`, ordered: `admin` implies `write` implies
  `read`.
  - `read`: search, get_chunk, get_document, list the collection.
  - `write`: ingest, create, update and delete documents, through the HTTP API and the
    CLI. MCP is read-only; write tools over MCP come from pg-retrieve-wiki.
  - `admin`: grant and revoke rights, rebuild the index, delete the collection.
- **Service administrator.** A principal or group named in config (`auth.admins`). Can
  create collections, grant any role, run bulk re-embedding across collections, and
  manage principals. This is the only right that is not per collection.
- **Grant.** `(subject, collection pattern, role)`. The subject is a principal or a
  group. The pattern is a collection name or a prefix with a trailing `/*`
  (`delphi/*`). A principal's effective role on a collection is the highest role over
  all grants that match, for the principal itself and for every group it belongs to.
- **No anonymous access.** Every request carries a principal. CERN SSO offers social
  login, so anyone who should read a collection can obtain an identity and a grant.

### 1.3 Authentication providers

Chosen by config (`auth.providers`, several may be active; the first that accepts the
request wins).

Both kinds of credential arrive as `Authorization: Bearer ...` and are told apart by
form: a pg-retrieve token starts with `pgr_`, a JWT has three dot-separated parts.

- **`token`** (always available). Bearer tokens issued by pg-retrieve, for agents,
  scripts and ingestion jobs. A token is `pgr_` followed by a random 256-bit secret,
  shown once at creation; the database stores only a SHA-256 hash,
  the owning principal, a label, creation and expiry time, last use, and an optional
  restriction to a role ceiling and collection pattern (so a user can mint a read-only
  token for one collection to hand to an agent), plus the `full_text` property that only
  a service administrator sets (1.13). Tokens act as the owning principal, never with
  more rights than the principal has at request time.
- **`oidc`**. Validates a JWT (signature, issuer, audience, expiry) from one of the
  configured issuers (`auth.issuers`, each with a name, discovery URL, audience and JWKS
  cached), for people signed in through a UI. Several issuers may be active
  at once; each is configured on its own, including where its users' groups come from
  (1.4). CERN SSO (Keycloak) and Authentik are both OIDC, so one provider covers them.
  The principal is created on first sight with `subject` = `<issuer name>:<sub>`, so the
  same person signing in through two issuers is two principals; there is no account
  linking. Claims used for name, email and the user name for group lookups are
  configurable per issuer. How tokens are validated and what a sign-in records: 1.12.
- **`header`** (optional, for deployments behind a trusted proxy that authenticates,
  such as an OpenShift OAuth proxy). Trusts a configured header for the subject. Off by
  default and refused unless the proxy's network is the only route.

Plugins implement one small interface: `authenticate(request) -> Principal | None`.
Providers are loaded through Python entry points, so a CERN-specific provider can live
in a separate package.

### 1.4 Group providers

Group sources are configured per issuer (`auth.issuers.<name>.groups`), so that tokens
from CERN SSO bring CERN e-groups and tokens from an Authentik instance bring its groups,
in one service or in two. Memberships from all sources of a principal are unioned. Group
names are prefixed per source (`egroup:delphi-members`, `authentik:mbi-staff`,
`local:admins`) so that sources cannot collide.

Built-in sources:

| Source | Where memberships come from | When they are known |
|---|---|---|
| `static` | a mapping in the configuration or a YAML file, or the `group_members` table (1.7) | always |
| `claim` | a claim of the OIDC token (path and prefix configurable): `groups` from Authentik, `cern_roles` from CERN SSO | at each OIDC sign-in |
| `ldap` | a directory looked up by user name: the groups the user is a member of, under a base DN, optionally with nested groups | at any time |
| `authentik` | the Authentik API, looked up by user name with a service token | at any time |

- **CERN e-groups** are reached with `ldap` configured for CERN's directory, or with
  `claim` on `cern_roles` when the application portal maps roles to e-groups. `ldap` is
  preferred: any e-group can be granted without defining a role first. The core has no
  e-group code; CERN values are configuration (CLAUDE.md). How CERN's directory exposes
  e-groups and nested membership is to be verified (`docs/cern-infrastructure.md`).
- **Authentik groups** arrive with `claim` on `groups`, and with `authentik` for requests
  without an OIDC token.
- Further sources implement `groups(principal) -> set[str]` and register under the entry
  point `pg_retrieve.group_sources`.

**Requests with a pg-retrieve token.** An agent or an ingestion job authenticates with a
token (1.3), which carries no OIDC claims. Its groups are therefore:

- from lookup sources (`ldap`, `authentik`, `static`), current within the cache TTL;
- from `claim` sources, the memberships recorded at the principal's last OIDC sign-in,
  but only while that sign-in is younger than `auth.claim_max_age` (default 7 days).
  After that the claim groups lapse until the user signs in again, so a membership
  removed at the identity provider stops working for tokens within that time at most.

`GET /me` shows each membership with its source and when it was last confirmed.

**Caching and failures.** Lookups are cached per principal for `auth.group_cache_ttl`
(default 300 s). If a lookup source fails, its last result is used while younger than
`auth.lookup_stale_max` (default 1 day); after that the source contributes no groups
(fail closed) and the failure is logged and shown on `/ready`. Revoking a grant takes
effect immediately; losing a membership takes effect after the cache TTL for lookup
sources, or after `claim_max_age` for claim sources seen only through tokens.

### 1.5 Enforcement

- Every request resolves a principal and its effective role per
  collection once, then the core API takes the readable collection set as an argument.
  The search SQL filters on that set before ranking, in the same place as the metadata
  filters, so hidden collections never influence scores, counts or facets.
- Unauthorised access to a collection returns 404, not 403, for read operations, so
  existence is not revealed. Write and admin operations on a collection the principal
  can read return 403.
- Listing collections returns only those with at least `read`.
- `get_document` and `get_chunk` check the collection of the object, not a collection
  named by the client.
- The MCP server applies the same checks. Over HTTP it takes the bearer token from the
  request. Over stdio it reads a token from the environment (`PG_RETRIEVE_TOKEN`) and
  acts as that principal.
- The ingest CLI is an API client like any other. Nothing but the service itself holds
  database credentials. See 1.6 for how bulk loads stay fast under this rule.

**Connections and transactions (decided 2026-12-26).**

- **One at a time.** Nothing that holds a pooled connection waits for a second one, else
  as many requests as the pool has connections wait for each other. So a service with
  `database.pool_max: 1` is slow but works, which the tests use.
- **Authentication comes first**, in transactions of its own, before the request takes
  its connection. The token row that gets a new `last_used_at` is therefore locked for a
  moment only, not for the length of a search, and requests that share a token do not
  wait for each other. `last_used_at` also counts requests that fail later.
- **No connection during outside calls**: issuers, group sources, and the models of a
  search or of `index:embed` (13.10).
- **Commit before the answer.** A request is one transaction, committed before the
  response is sent. A success means that the write is stored and visible to the next
  request; a commit that fails is a 500.
- **Denied actions** are audited after the refused request's transaction has been rolled
  back and its connection returned.

### 1.6 Bulk loads through the API

Bulk ingest never writes to the database directly. The reasons: one code path for
access checks and audit, no database credentials outside the service, and the server
can validate every batch against the collection's embedding fingerprint and chunker
version before anything lands. The cost is small: the slow part of a bulk load is
embedding, not insertion.

- **Embedding worker.** The worker command (`pg-retrieve fill`, 10.4) on a GPU host
  (a T4 on ml.cern.ch) reads the stored documents from the service, chunks them with
  the shared chunker library, embeds through a self-hosted
  OpenAI-compatible server (vLLM, 14.3) next to it, and posts batches of chunks with their vectors to
  `POST /collections/{name}/index/chunks`. Each batch states the document id,
  the document `version` (the SHA-256 of its text, 9.2), the chunker version and the
  embedding fingerprint (14.3). The server rejects a batch
  whose fingerprint or chunker version differs from the index's, inserts with COPY, and
  updates the lexical index in the same transaction. A batch of 256 chunks with 1024-dimensional vectors is about 1 MB;
  the full DELPHI corpus is about 600 requests.
  The worker's model entry has the same fingerprint as the service's entry for the
  gateway model, but its vectors come from another server, so the compatibility check
  (14.3) must pass before a worker fills an index that the service queries through
  another endpoint: the query vectors and the document vectors are made by different
  servers.
- **Without a GPU.** The same endpoint accepts chunks without vectors when the server
  can call the index's model (10.4). The server then embeds them with its configured
  `openai` backend, in batches, rate-limited, through the embedding queue (10.3), and
  the vector leg finds the document when its vectors are complete. Lexical search works
  immediately. This is the path for small updates from a laptop or a CI job. Simpler
  still, a client sends whole documents (10.2) and the server chunks them too.
- **Through a batch API (proposed).** Where the configured endpoint offers the OpenAI
  batch API (`/v1/files`, `/v1/batches`, one `/v1/embeddings` request per JSONL line
  with `custom_id`), a worker without a GPU can embed a bulk load or a re-embedding
  there instead of through the online route. It posts the documents with `fill: none`,
  writes the chunks' document texts with the model's `document_prefix` into batch
  files (keyed by `custom_id` = document version and `seq`), submits them, and when a
  batch completes downloads the output and posts the chunks with vectors as above. It
  is the same model on the same endpoint, so the fingerprint is the same and the server
  sees an ordinary worker; the compatibility check compares batch and online vectors
  once. The job (batch ids and which documents they cover) is client state, so the
  command can stop and resume (`submit`, `status`, `collect`) across a completion
  window of up to a day; the service stays stateless. No second outbound destination:
  the batch API is a route of the configured endpoint. Not specified further until an
  endpoint offering it for embeddings has been checked.
- **Idempotency.** A document whose `version` and fingerprint already match is
  skipped. Changed documents replace their chunks atomically. The manifest from the
  upstream repository (`md/manifest.jsonl`) is the natural driver: the CLI compares
  its hashes with `GET /collections/{name}/documents?fields=hash` and posts only the
  difference.
- **Re-embedding.** A model change is a rebuild of the index (3.5), started by an admin
  and filled by the worker, or by the server from the stored documents. Lexical search
  goes on meanwhile. Where the vector leg must not be interrupted, a copy of the
  database is rebuilt and the service switched to it (3.7).
- **Credentials.** The worker uses a personal token with role ceiling `write` and
  pattern `delphi/*`, created with an expiry of a few days; posting
  chunks needs `write`. Starting a rebuild (3.5) needs `admin`. The token never leaves the user's namespace on ml.cern.ch.

### 1.7 Standalone interface

Kept minimal. All of it is also available to OIDC deployments.

- CLI (`pg-retrieve auth ...`): create a principal, create a token for a principal, list
  and revoke tokens, add or remove a static group member, grant and revoke, list grants.
  The first service administrator is bootstrapped from config or by this CLI with
  database access.
- HTTP, for every authenticated principal: `GET /me` (identity, groups, effective roles
  per visible collection), `GET /me/tokens`, `POST /me/tokens` (label, expiry, optional
  role ceiling and collection pattern; returns the secret once), `DELETE /me/tokens/{id}`.
- HTTP, for collection admins: `GET/POST/DELETE /collections/{name}/grants`.
- No web page. The core has no user interface: signing in and managing tokens in a
  browser belong to the general UI (pg-retrieve-chat), which calls `/me` and
  `/me/tokens` with the signed-in user's OIDC token. Without that UI, tokens are made
  with the CLI or over HTTP.

**Details (decided 2026-11-29, when implementing tokens):**

- **Local principals** have a subject without `:` (`dliko`, `ingest-delphi`). OIDC
  subjects always contain one (`<issuer>:<sub>`, 1.3), so the two never collide, and an
  entry of `auth.admins` can name either a principal subject or a group.
- **Tokens** are `pgr_` followed by 43 characters of URL-safe base64 (32 random bytes).
  The database keeps the SHA-256 of the whole string. A token is valid while it is not
  revoked, not expired and its principal is not disabled; otherwise the request is 401,
  as is a request without a token. `last_used_at` is updated at most once a minute.
- **Expiry.** Every token expires: `expires_in_days` defaults to `auth.token_default_days`
  (90) and may not exceed `auth.token_max_days` (365), for the CLI as for HTTP.
- **Operators** list and revoke the tokens of anyone with the CLI (added 2027-01-01):
  `auth token list [<principal>]` and `auth token revoke <id>`. Over HTTP a principal
  manages only their own, and needs an unrestricted token for it, so without the CLI
  stopping a leaked token took a more powerful one. The list has the id, state (`active`,
  `expired`, `revoked`, or `disabled` with its principal), owner, label, restrictions and dates,
  never the token or its hash.
- **Restricted tokens.** A token's `role_ceiling` caps every role it yields, and its
  `collection_pattern` hides every collection that does not match. Service-administrator
  powers need a token with neither restriction, so a token handed to an agent can never
  administer the service. Likewise only an unrestricted token may create or revoke
  tokens (`/me/tokens`); otherwise a restricted token could mint an unrestricted one.
- **Reserved segments.** Collection names may contain `/`, so the words that follow a
  collection in the API (`grants`, `documents`, `index`, `lexicons`, `profiles`,
  `diff`) may not be a segment of a collection name.
- **Patterns.** A grant or token pattern is a collection name, matching that collection
  only, or a prefix with `/*` (`delphi/*`), matching every collection below it but not
  `delphi` itself. There is no pattern for all collections; service administrators have
  that.
- **Static groups** are stored without prefix and appear with the static source's prefix
  (default `local:`): a member of `admins` in `group_members` is in `local:admins`.
- **Grants over HTTP.** A collection admin grants and revokes on that collection's exact
  name; `GET /collections/{c}/grants` also shows the prefix grants that reach it, marked
  `inherited`, which only a service administrator changes (CLI or `POST /grants`).
- **The first administrator.** `pg-retrieve auth principal create <name>`, then
  `pg-retrieve auth token create <name>`, run with database access; the name, or a group
  it is in, must be listed in `auth.admins`.

### 1.8 Audit

An append-only table records admin and write actions: time, principal, action,
collection, object id, outcome. Reads are not audited. Retention is configurable.

### 1.9 Data model (auth part)

```
principals(id, subject UNIQUE, issuer NULL, username NULL, display_name, email,
           created_at, signed_in_at NULL, disabled)                     -- 1.12
principal_groups(principal_id, group_name, source, confirmed_at,
                 PRIMARY KEY (principal_id, group_name, source))  -- 1.4
tokens(id, principal_id, hash UNIQUE, label, created_at, expires_at, last_used_at,
       role_ceiling, collection_pattern, full_text, revoked_at)   -- full_text: 1.13
group_members(group_name, principal_id)            -- static provider only
collections(id, name UNIQUE, description, created_at)
indexes(id, collection_id UNIQUE, chunker, chunker_version, embed_model,
        embed_fingerprint, embed_dim, normaliser, normaliser_version,
        lexicon_id NULL, lexical_backend, created_at)     -- one per collection (3)
lexicons(id, collection_id NULL, name, version, hash, body jsonb, created_by,
         created_at, UNIQUE (collection_id, name, version))   -- NULL = service scope
grants(id, subject_kind {principal,group}, subject, collection_pattern, role,
       granted_by, created_at)
audit(id, at, principal_id, action, collection, object_id, outcome, detail)
```

Documents reference `collections.id`; chunks and vectors reference `indexes.id`. A
document belongs to exactly one collection.

### 1.10 Configuration

Values here are examples for two deployments; none is a default in code (14).

```
auth:
  providers: [token, oidc]          # order matters
  issuers:
    cern:                           # CERN SSO, a Keycloak realm
      discovery: https://auth.cern.ch/auth/realms/cern/.well-known/openid-configuration
      audiences: [pg-retrieve]
      name_claim: name
      email_claim: email
      username_claim: cern_upn
      groups:
        - source: ldap
          url: ldaps://xldap.cern.ch
          user_base_dn: OU=Users,OU=Organic Units,DC=cern,DC=ch
          user_filter: "(cn={username})"
          base_dn: OU=e-groups,OU=Workgroups,DC=cern,DC=ch
          prefix: "egroup:"
          nested: true              # Active Directory's in-chain rule (1.12)
    mbi:                            # the institute's Authentik
      discovery: https://auth.example.org/application/o/pg-retrieve/.well-known/openid-configuration
      audiences: [pg-retrieve]
      username_claim: preferred_username
      groups:
        - source: claim
          path: groups
          prefix: "authentik:"
        - source: authentik
          url: https://auth.example.org
          token_secret: PGR_AUTHENTIK_TOKEN
          prefix: "authentik:"
  static_file: /etc/pg-retrieve/groups.yml
  group_cache_ttl: 300
  claim_max_age: 604800             # 7 days, in seconds
  lookup_stale_max: 86400
  admins: ["egroup:delphi-kb-admins", "local:admin"]
```

### 1.11 Decisions taken

Decided here, change if wrong:

- One `oidc` provider for both CERN SSO and Authentik, rather than one plugin each.
- Several issuers per service, each with its own group sources; no account linking
  (decided 2026-11-28). CERN uses its Keycloak SSO with e-groups, MBI most likely its own
  Authentik with Authentik groups.
- E-groups through a generic `ldap` source configured for CERN's directory, not through
  CERN-specific code; Authentik groups through the token claim and the Authentik API
  (decided 2026-11-28).
- Claim groups recorded at sign-in carry over to token requests for at most
  `auth.claim_max_age` (proposed 2026-11-28).
- Grants on name prefixes (`delphi/*`) instead of a separate tenant object. An
  experiment is a prefix plus a group.
- 404 for hidden collections.
- Service administrators come from config, not from the database, so a lost database
  cannot lock everyone out.
- No anonymous access (decided 2026-11-16): social login through CERN SSO covers
  outside readers.
- Bulk loads go through the API with precomputed vectors (decided 2026-11-16), see 1.6.
- OIDC with PyJWT and LDAP with bonsai as an optional extra (decided 2026-12-05), see
  1.12.
- The core serves no web page (decided 2026-12-23). The `/ui/me` page of 2026-12-05,
  with its sign-in and `/ui/config`, is dropped: personal tokens are part of the general
  UI, and tests use a fixed token from the environment (`PG_RETRIEVE_TOKEN`).
- Restricted text depends on the caller: every document is indexed, but the text of a
  document whose configured rights field is not open reaches only `full_text` tokens,
  an agent acting with one on a user's behalf, and the collection's writers; others get
  a short snippet and metadata (decided 2026-12-20), see 1.13.

### 1.12 OIDC and group sources: implementation (decided 2026-12-05)

This section settles how 1.3 and 1.4 are built. The `header` provider is not part of
this step.

**Libraries.**

- JWTs are checked with PyJWT (`PyJWT[crypto]`, a core dependency). Discovery
  documents and JWKS are fetched with httpx, which the service already uses.
- The `ldap` source uses bonsai, an asyncio-native client whose Linux wheels bundle
  OpenLDAP's libldap, in the optional extra `ldap` (`pip install pg-retrieve[ldap]`). A
  configuration with an `ldap` source on an install without the extra fails at start
  with a message naming the extra. ldap3 was the first choice and was replaced on
  2026-12-05: its last release is from 2021 and it relies on deprecated pyasn1 APIs.
- The `authentik` source uses httpx.

**Issuer configuration** (`auth.issuers.<name>`):

| Key | Default | Meaning |
|---|---|---|
| `discovery` | required | URL of the OpenID discovery document |
| `audiences` | required | accepted `aud` values; a single string is accepted as a list of one |
| `algorithms` | `[RS256, ES256]` | accepted signature algorithms; `none` and the `HS*` family are refused whatever is configured |
| `leeway` | 60 | seconds of clock skew allowed on `exp`, `nbf` and `iat` |
| `timeout_ms` | 5000 | for discovery and JWKS requests |
| `name_claim`, `email_claim`, `username_claim` | `name`, `email`, `preferred_username` | 1.3 |
| `groups` | `[]` | group sources of this issuer's principals (1.4) |

**Discovery and keys.**

- At start, the service fetches each issuer's discovery document and keeps its
  `issuer`, `jwks_uri`, `authorization_endpoint`, `token_endpoint` and
  `end_session_endpoint`, then the JWKS. A failure is a warning: the issuer is
  `unavailable` and is retried on demand, at most once a minute.
- Keys are cached per issuer. A token whose `kid` is not in the cache triggers one
  refetch of the JWKS, at most once a minute per issuer, so a key rotation is picked up
  and junk tokens cannot make the service hammer the identity provider.
- The service never fetches anything named by a token: the issuer is chosen from
  configuration, never from the token's URLs.

**Validating a bearer JWT.**

1. A bearer value with three dot-separated parts is a JWT; one starting with `pgr_` is a
   pg-retrieve token (1.7). Anything else is 401.
2. The `iss` claim, read without verification, selects the issuer whose discovery
   `issuer` equals it exactly. When none does, the issuers that could not be read yet are
   tried again, at most once a minute each; still no match: 401.
3. The header's `kid` selects the key (refetching as above). The signature is verified
   with an algorithm from `algorithms` that fits the key type.
4. `iss`, `exp` and `sub` are required. `aud` (a string or a list) must contain one of
   `audiences`. `exp`, `nbf` and `iat` are checked with `leeway`.
5. Failure is 401 with `WWW-Authenticate: Bearer error="invalid_token"`; the reason is
   logged, not returned. A token from an issuer that is `unavailable` is 503 with
   `Retry-After: 60`, since the token may be valid and a client should not discard it.

A verified token is remembered in process, keyed by its SHA-256, until its `exp`
(`auth.oidc_cache_size` entries, default 10,000, least recently used dropped), so the
signature is checked once per token and replica. The principal row is still read on
every request, so disabling a principal in pg-retrieve takes effect at once. Revocation
at the identity provider is not seen before the token's `exp`, as for any JWT access
token.

**Sign-in.** The first time a replica verifies a given token counts as a sign-in. In one
transaction it:

- creates or updates the principal with `subject` `<issuer>:<sub>`, `issuer` the
  issuer's name, `username` from `username_claim`, and `display_name` and `email` from
  their claims (a claim absent from the token keeps the stored value);
- sets `principals.signed_in_at` to now;
- replaces the principal's rows of each `claim` source in `principal_groups` with the
  groups in the token, `confirmed_at` now.

Several replicas seeing one token make several identical sign-ins, which is harmless. A
disabled principal stays disabled; its requests are 401.

**Groups of a request.** Every principal gets the groups of `auth.groups` (default
`static`), so an administrator can put an OIDC principal into a static group with the
CLI; this widens 14.4, where `auth.groups` applied only to principals without an
issuer. A principal with an issuer also gets that issuer's sources:

- `claim` sources: for a JWT request, the groups in the token itself; for a request with
  a pg-retrieve token, the stored rows while `signed_in_at` is younger than
  `auth.claim_max_age` (1.4).
- Lookup sources (`ldap`, `authentik`): looked up by `username` (from the token, or the
  stored one for a pg-retrieve token). A principal without a user name gets no lookup
  groups, and that is logged once.
- An issuer removed from configuration contributes nothing; its principals keep only
  the `auth.groups` groups.

Lookup results are cached in process per source and user name for
`auth.group_cache_ttl`, and each fresh result is written to `principal_groups` with
`confirmed_at` now. When a lookup fails, the stored rows of that source are used while
`confirmed_at` is younger than `auth.lookup_stale_max`; after that the source gives
nothing (fail closed), as in 1.4. `/ready` lists each source's last failure.
Requests that need the same lookup at the same time share one, and its result. Replicas
can still store a result for one principal at once, so storing it locks the principal's
row.

**The `ldap` source.**

| Key | Default | Meaning |
|---|---|---|
| `url` | required | `ldaps://` or `ldap://` with StartTLS; certificates are verified |
| `bind_dn`, `bind_password_secret` | null | anonymous bind when unset |
| `user_base_dn` | `base_dn` | where users are found |
| `user_filter` | `(uid={username})` | finds the user's entry |
| `base_dn` | required | where groups are found |
| `group_filter` | `(member={user_dn})` | finds the user's groups |
| `group_name_attr` | `cn` | the attribute that becomes the group name, after `prefix` |
| `nested` | false | include groups reached through other groups |
| `timeout_ms` | 5000 | per lookup |
| `ca_file` | null | CA bundle for the server certificate; null: `SSL_CERT_FILE`, else libldap's default (16.4) |

- `{username}` and `{user_dn}` are escaped for LDAP filters (RFC 4515) before they are
  substituted.
- A lookup finds the user's entry, then the groups. No entry, or more than one, gives no
  groups.
- `nested: true` replaces `member=` in the group filter by Active Directory's in-chain
  rule (`member:1.2.840.113556.1.4.1941:=`). Other directories leave it false and
  write their own `group_filter`.

**The `authentik` source.** `GET {url}/api/v3/core/users/?username=<username>` with
`Authorization: Bearer <token_secret>`; the groups are the `name` of each entry of the
user's `groups_obj`. Exactly one user must match, otherwise no groups. To be checked
against the Authentik version deployed.

**Tokens passed on by other services.** pg-retrieve-chat and pg-retrieve-agent send the
user's access token on to the core. The core accepts it when its `aud` is in `audiences`; it does no token
exchange itself.

**Tests.** A test issuer with a generated RSA key, its discovery document and JWKS
served through an httpx mock transport; a fake directory for the `ldap` source, and
an OpenLDAP container for an integration test;
an httpx mock for Authentik. No network.

**Settled when implementing (2026-12-05).**

- Until its discovery document has been read, an issuer is matched by its discovery URL
  without `/.well-known/openid-configuration`, a trailing slash in either being ignored
  (Authentik's `iss` has one), so a token of an issuer that was down at start gets 503,
  not 401. Once the document is read, only its `issuer` counts, exactly.
- A token without `kid` is accepted only when the issuer publishes exactly one signing
  key. JWKS entries with `use` other than `sig` are skipped.
- A claim source's rows in `principal_groups` have `source` `claim:<path>`; static
  groups appear with source `static` and no `confirmed_at`. `/me` lists every group as
  `{name, source, confirmed_at}`.
- For an OIDC token, `/me` reports `token` with `id` null and `label` `oidc:<issuer>`.
- A rejected bearer of either kind gets `WWW-Authenticate: Bearer error="invalid_token"`;
  a request without one gets plain `Bearer`. MCP answers the same, and 503 likewise.
- The sign-in runs on its own connection and commits at once, so a request that fails
  later does not undo it. A remembered token whose principal was deleted signs in again.
- `/ready` reports `issuers` as `{name: ok | unavailable}`; like models, they never make
  the service unready.
- A lookup source's `principal_groups.source` is `<source>:<prefix without the colon>`
  (`ldap:egroup`, `authentik:authentik`). Lookups happen for any request of a principal
  with an issuer, whatever the token, after the static and claim groups. `/ready`
  reports `group_sources` as `{key: {status: ok | failing, last_failure}}`.
- The `ldap` source searches groups with paged results (500 per page), so a user in
  hundreds of e-groups is not cut at the server's size limit. The `authentik` source
  has a fixed 5 s timeout and sends `include_groups=true`.
- The `ldap` source talks TLS only: `ldaps://`, or StartTLS on `ldap://`, with the
  certificate and host name verified. `ca_file` names a CA bundle where the server's
  CA is not in the default trust store (a container image without the CERN CA).
- Tests: a fake directory for the unit tests, and `scripts/test-ldap.sh` starting an
  OpenLDAP with a throwaway CA for live tests (LDAPS, StartTLS, bind, an untrusted
  certificate, paging), run in CI as well.
- The service builds its lookup sources at start: a missing bonsai or a missing secret
  stops it there, not at the first request.

**To verify at CERN** (`docs/cern-infrastructure.md`): the `sub` and user-name claims of
CERN SSO tokens; the `aud` of an access token for an application registered in the
application portal, and whether a token passed on by pg-retrieve-agent needs token
exchange; access-token lifetime; CORS on the token endpoint for a public client; and,
on xldap, the user filter and a real nested lookup. Anonymous bind, TLS, paging, the
base DNs and the in-chain rule were checked on 2026-12-05.

### 1.13 Restricted text (decided 2026-12-20)

Some deployments index documents whose text they may mine and quote briefly but not
hand out in full, such as publisher versions of papers. Every document is indexed and
searched; what a caller receives of its text depends on the caller. The core knows no
licence: which documents are restricted and who reads them in full is configuration
and a token property.

- **Which documents.** With `access.restricted_text.enabled` (default `false`), a
  document is *open* when its value of the profile field named by
  `access.restricted_text.field` (default `rights`, a `keyword` field, 7.3) is one of
  `access.restricted_text.open` (a list of values, no default), and *restricted*
  otherwise, including when the value is missing or the collection's profile does not
  declare the field. Unknown means restricted. With the feature off, every document is
  open and nothing below applies; the header `X-PGR-Agent-Token` is then ignored.
  Values are compared exactly. `open` must be given when the feature is enabled, else
  the service does not start; an empty list restricts every document.
- **Who reads in full.** A request may read restricted text in full when
  - its token carries `full_text` (below), or
  - its effective role on the document's collection is `write` or `admin`, since ingest
    clients and `fill` read the stored documents (10.4) and writers know what they
    wrote. A token's ceiling counts (1.3): a writer's token capped at `read`, as one
    hands to an agent, gets the limited form (decided 2026-12-25).

  A JWT from an issuer never carries `full_text`; neither do personal tokens, except one
  a service administrator explicitly asks for (below). Readers without either get the
  limited form.
- **The `full_text` property.** A boolean on a token, set at creation and never
  changed. Only a service administrator creates such a token, with the CLI (`pg-retrieve
  auth token create <principal> --full-text`) or `POST /me/tokens` from an unrestricted
  token; any other request for it is 403. It adds no collection: the token still reads
  only what its principal may read. The new token may itself have a role ceiling and a
  pattern. `/me` and `/me/tokens` show `full_text: true` on the tokens that carry it and
  nothing on the others, and the audit entry of the creation records it.
- **On behalf of a user.** An agent such as pg-retrieve-agent passes the user's bearer
  token on (8.6), so the user's collection rights apply. To read restricted text in
  full for that user it adds its own `full_text` token in the header
  `X-PGR-Agent-Token`. The core then checks both: the collections are those the user's
  credential can read, and restricted text is full when the agent token is valid,
  unrevoked and carries `full_text`. The agent token's own collection rights play no
  part, and an agent token without `full_text`, or an invalid one, is 401, so a
  misconfiguration fails loudly instead of silently limiting. That 401 has `detail`
  `{"header": "X-PGR-Agent-Token"}` and does not call the bearer token invalid, so a
  client does not sign its user out. The header is accepted
  only with a bearer credential; it never authenticates a request alone. The agent is
  then responsible for what it passes on (its output guard, 8.6); the core records the
  agent token's id in spans (15.3), not in the audit, since reads are not audited (1.8).
- **The limited form.** For a restricted document and a caller who may not read it in
  full:
  - search hits (11.3, 13.9) carry a snippet of at most
    `access.restricted_text.snippet_chars` (default 200) characters, chosen as for
    `text: snippet`, whatever `text` asks for;
  - `get_chunk` (4.9, 11.4) returns the same snippet, centred on the chunk start; both
    carry it as `snippet`, without `text`;
  - `get_document`, the document endpoint with any selector and the MCP resources
    (4.5, 4.9) return the citation fields, `total_lines`, the metadata and `source`,
    with `text` `null`; MCP resources return a short Markdown note naming the document,
    its rights value and its `source`, so a client can link the original. A selector is
    still resolved: `lines`, `pages` and `heading_path` describe the whole selection,
    whatever the cap, and `next` is `null`, as there is nothing to continue with. A
    bounded read cuts long lists in the metadata as `outline` does (4.9);
  - `outline`, `list_documents`, `list_collections`, `/resolve`, `/visible` and
    `/changes` are unchanged: headings, metadata and summaries are not the text.

  Every such response marks the text with `text_limited: true`. The model endpoints
  still see full text for embedding, expansion over hits and rerank, which is mining
  inside the service, not output to the caller.
- **`rights` on every hit.** With the feature on, every search hit, `get_chunk` and
  reading response carries `rights` (the field's value or `null`) without being asked
  for in `fields`, and `text_limited`, so a client and the agent's guard can act on
  them. `outline` stays as it is (decided 2026-12-25), and an MCP resource is plain
  Markdown with no place for either.
- **One place decides.** The text of documents and chunks leaves the database code in a
  wrapper that no response can serialise. Only `pg_retrieve.access` turns it into
  output, for a caller, their role and the document, so an endpoint that forgets to ask
  fails instead of leaking. A new query that selects text must wrap it the same way.
- **What it does not prevent.** A snippet follows the query, so a persistent reader can
  collect a text piece by piece with many searches. The rule limits what is handed out
  per request; rate limits (4.7, not built yet) would be the means against collecting.
- **Scope.** This is the one licence rule in the core: it limits text by a configured
  field. Quotation limits in answers (the guard), links to originals and which values a
  deployment counts as open are the deployment's and the agent's.

## 2. Lexical normaliser

### 2.1 Purpose

Lexical search must find a physics symbol whatever its spelling: `αs`, `alpha_s`,
`$\alpha_{S}$` and `α_s` are one term, `e+e−`, `$e^+e^-$` and `e- e+` are one term.
PostgreSQL's tokenisers see single letters and operators instead. The sibling repository
solved this for qmd with `k8s/qmd/searchnorm.mjs`: one function applied to every document
before indexing and to every lexical query, so all spellings meet on one canonical token.
pg-retrieve ports that design. The embedding leg never sees the normaliser; results always
show the raw text.

### 2.2 Interface

A normaliser is a plugin, loaded through a Python entry point, selected in the index
settings (section 3):

```python
class Normaliser(Protocol):
    name: str  # "none", "physics", or a third-party name
    version: str  # changes whenever the output can change (code or lexicon)

    def normalize(self, text: str) -> str: ...

    def split(self, text: str) -> tuple[str, list[str]]: ...  # prose, symbol tokens


class NormaliserFactory(Protocol):
    uses_lexicon: bool

    def __call__(self, lexicon: dict | None) -> Normaliser: ...
```

The factory is the entry point. A normaliser that uses a lexicon receives the parsed
lexicon version the index names (2.6); it never reads files.

- `normalize` keeps newlines outside math spans, so line-based snippet selection still
  works, and returns lowercase ASCII tokens for symbols with plain words unchanged.
- `split` returns the same output as `normalize` in two parts: the prose, with each
  symbol token replaced by a space, and the symbol tokens in order. The backends index
  the two differently (2.4). `none` returns the text and no symbols.
- Both lexical backends call it: on the document text before `to_tsvector` or the BM25
  index, and on the lexical query before `to_tsquery` or the BM25 query. Nothing else
  calls it.
- The index stores `normaliser`, `normaliser_version` and, for normalisers that use
  one, the exact lexicon version (2.6). A mismatch at ingest is an error. A new
  normaliser version takes effect with a rebuild (3.5), which keeps chunks and vectors.

Built-ins:

- `none`: identity. The default for a general corpus.
- `physics`: began as the port of `searchnorm.mjs`, driven by a lexicon (2.3, 2.6); what
  code version 2 does beyond it is in 2.8.

### 2.3 Lexicon format

The `physics` normaliser separates code from data. The code handles what needs a parser:
math span detection (`$...$`, `$$...$$`, `\(...\)`, `\[...\]`, one span per line),
sub- and superscript folding (`B^0_s` and `B_s^0` to `b0s`, charge before subscript, a
numeric power after a subscript dropped), stripping of font wrappers and layout commands,
`\bar`, `\sqrt`, units, and stemmer protection. Everything that is a table lives in a
JSON lexicon, stored in the database and managed through the API (2.6), so another domain
can change the vocabulary without code or a redeploy:

```
{
  "version": "1",
  "greek":        {"α": "alpha", ...},           // Unicode letter to name
  "latex_greek":  ["alpha", "beta", ...],        // LaTeX names kept as tokens
  "latex_names":  ["sin", "cos", "sqrt", ...],   // other LaTeX commands kept
  "subscripts":   ["had", "T", "Z", ...],        // subscripts folded into the token
  "pairs":        {"e": "e", "μ": "mu", ...},    // X+X− pairs: epem, mupmum
  "particles":    "ZWBDKH",                      // letters that take a charge
  "charges":      {"+": "p", "-": "m", "±": "pm", "0": "0", "*": "star"},
  "units":        ["TeV", "GeV", "MeV", "pb", "fb", ...],
  "aliases":      {                              // new: long tail, canonical token first
    "alphasx":  ["strong coupling constant"],
    "sqrtsx":   ["centre-of-mass energy", "center-of-mass energy", "/s**\\(1/2\\)/"],
    "wpm":      ["W boson"]
  }
}
```

- The first seven tables are exactly what the sibling repository exports with
  `delphi-kb-searchnorm export`, so the two stay in step by copying one file. The
  export has no `units`; the code then uses the list built into the original
  (`TeV GeV MeV keV eV pb fb nb mb mrad rad cm mm ns ps`). `subscripts` is accepted and,
  as in the original, not used.
- `aliases` is new. Each value is a list of literal phrases, or regexes written between
  slashes, replaced by the canonical token in both documents and queries. Regexes are
  accepted only from service administrators (2.6), because a pathological pattern can stall
  the service. This is where an
  LLM-built lexicon of the long tail goes, and where a different domain adds its own
  vocabulary. Longer phrases are applied first. A phrase is matched case-insensitively on
  word boundaries, with any run of whitespace between its words. Aliases are applied
  before the other prose rules, and the canonical token is used as written (no `x`
  suffix is added). Since code version 2 a phrase is also looked for inside formulas, after
  fonts and layout are gone and without regard to spaces, so a LaTeX spelling is one more
  phrase: `"jpsi": ["J/ψ", "J/\\psi"]`. Regexes are for text only.
  A phrase that ends in a Greek letter may be followed by a Latin one (`J/ψK`).
- A sign after a particle that `charges` does not name is not a charge, and the text stays
  as it is.
- The `version` field inside the file is informative. The normaliser's `version` is
  `physics-<code version>-<lexicon hash>`, where the hash is the first 12 hex digits of
  the SHA-256 of the canonical JSON (sorted keys, no whitespace), so equal content gives
  an equal version wherever it was uploaded.

### 2.4 Stemmer interaction

The `x` suffix on tokens with a word-like ending (`alphasx`, `sqrtsx`) was tuned for the
Porter stemmer of SQLite FTS5, which would otherwise cut `alphas` to `alpha`. PostgreSQL's
`english` configuration uses Snowball, which stems differently. Decision: the symbol tokens
must not be stemmed at all. On the tsvector backend the document text is split into two
weighted parts, prose through the `english` configuration and the symbol tokens through
`simple`, concatenated into one tsvector; the query does the same. On pg_textsearch the
index takes one configuration, so the same split is done with two columns and the scores
are added. If that proves too complex, the fallback is to keep the suffix protection and
verify the cases file against Snowball. Custom PostgreSQL dictionaries are not an option:
they need files in the server's share directory, which a managed service does not expose.

**Implemented (2026-12-02).** The port produced the original's output character for
character (until code version 2, see 2.8) and records the symbol tokens it emitted; `split` treats a word of the output
as a symbol when it equals one of them, so a plain word that happens to spell a symbol
token is indexed as one, which costs nothing. A chunk's tsvector is four parts (12.8):
the heading line's prose (`english`) and symbols (`simple`) with weight A, the body's
symbols (`simple`) with weight C and its prose (`english`) with weight D. The `x` suffix
is kept, so tokens equal qmd's and the DELPHI cases file applies unchanged; under
`simple` it is harmless. The cases pass against PostgreSQL 17's tokeniser, and symbol
tokens no longer meet their base words (`αs` does not find `α decay`).

### 2.5 Tests

The cases file format is domain-independent and ships with the normaliser:

```
{
  "same": [["αs", "α_s", "alpha_s", "$\\alpha_s$"], ...],     // one token each
  "has":  [["the Z° peak at √s = 91.2 GeV", ["z0", "sqrtsx", "91.2", "gev"]], ...]
}
```

`pg-retrieve normaliser check --lexicon <file or name@version> --cases <file>` runs them
through the service (`POST /lexicons/check`), so the result reflects the server's
normaliser code and the database tokeniser, and a user validating their own lexicon needs
no test code. The cases file may also have `"keep": [text, ...]`, texts that must come
out unchanged.

`POST /lexicons/check` takes `{"lexicon": "name@version" | {...}, "cases": {...},
"normaliser": "physics"}`: an inline lexicon is validated as an upload by
the caller would be (regexes only for service administrators). `same` and `has` run
in Python and against the database (the tsvector of 6.3, where `has` accepts a word as
the `english` stemmer stores it and a stopword as absent); `keep` in Python. The answer
is `{normaliser_version, lexicon, passed, failures}`. The CLI command is not built yet. The DELPHI cases file from the sibling repository is the
fixture for the `physics` normaliser, and must pass on both backends against the actual
database tokeniser, not only on the Python output.

### 2.6 Lexicon storage and API

Lexicons are data in the database, not files in the image or a mount, so the service
keeps no local state and several groups sharing one service can each have their own
vocabulary.

- **Objects.** A lexicon has a name and numbered versions. A version is immutable: an
  upload creates the next version with its content hash, and nothing is edited in place.
- **Scope.** A lexicon belongs to the service, since all collections use the same one (3.1).
  - Lexicons are uploaded by service administrators.
  - Until 0.7 a collection could have lexicons of its own. Their endpoints are gone. An
    index built with one is outdated (3.3) and keeps using it until it is rebuilt; the
    stored lexicon is deleted with its collection.
  - The package ships the `physics` lexicon (the DELPHI vocabulary exported from the
    sibling repository). The service registers it as a service lexicon at start-up when
    its hash is not yet present, so a fresh installation works without an upload.
- **An index pins a version.** The service configuration names the normaliser and, if it
  uses one, a service lexicon as `index.lexicon: name@version`. `name@latest` is refused
  there, since collections created at different times would get different versions. Each
  index records the exact version it was built with. A lexicon change is therefore a new
  version in the configuration and a rebuild of each collection (3.5), which redoes only
  the lexical data.
- **Validation.** On upload the server checks the JSON against the schema of 2.3, rejects
  unknown sections, and enforces a size limit
  (`lexicon.max_bytes`, default 1 MB). The normaliser factory must accept it.
- **Deletion.** A version referenced by any index cannot be deleted. Others can be
  deleted by whoever could upload them.
- **Reading.** Every authenticated caller can list and fetch the lexicons, so an
  evaluation can record exactly which vocabulary an index used.

Endpoints:

| Method and path | Right | Purpose |
|---|---|---|
| `GET /lexicons` | authenticated | service lexicons |
| `POST /lexicons/{name}` | service admin | upload the next version of a service lexicon |
| `GET …/lexicons/{name}/{version}` | as listing | fetch one version (`latest` allowed) |
| `DELETE …/lexicons/{name}/{version}` | as upload | delete an unreferenced version |
| `POST /lexicons/check` | `admin` on any collection | run a cases file against a lexicon, uploaded or given inline; stores nothing |

The response of an upload and a fetch carries `name`, `version`, `hash`, `scope`,
`created_by`, `created_at` and, on fetch, the lexicon itself.

**Details (decided 2026-11-29, when implementing storage):**

- **Body.** An upload's body is the lexicon JSON itself; its size is checked on the raw
  bytes before parsing.
- **Hash** is the SHA-256 hex of the canonical JSON (sorted keys, no whitespace); its
  first 12 digits are the lexicon hash in the normaliser version (2.3).
- **Idempotent uploads.** An upload equal to the latest version of that name returns it
  (`"created": false`) instead of adding a version, so start-up registration and
  re-runs of a deployment package add nothing.
- **References** are `name@<n>` or `name@latest`. For profiles (7.2), a collection's own
  object of that name wins over a service one.
- **Shape** (2.3): every section optional; unknown sections rejected; tables of strings
  where 2.3 shows them. The keys of `greek` are single letters, and no alias phrase is
  empty. An `aliases` entry between slashes is a regex: it must compile,
  and is accepted only from a service administrator (`POST /lexicons/check` is also open
  to collection admins).

### 2.7 Decisions taken

- Plugin interface with a lexicon-driven built-in, not a rule language (decided
  2026-11-16). The LaTeX handling needs a parser; the vocabulary is data.
- Lexicons are versioned, immutable objects managed through the API, owned by a
  collection or by the service, and pinned by indexes (decided 2026-11-19). Normaliser
  code stays a plugin in the image.
- Symbol tokens bypass stemming on both backends rather than relying on suffix
  protection (2.4), to be confirmed by the cases file on a real database. Confirmed for
  `tsvector` on 2026-12-02; the suffix is kept for compatibility (2.4).
- The normaliser interface has `split` beside `normalize` (decided 2026-12-02), because
  the two-part index of 2.4 needs to know which tokens are symbols.
- One `physics` lexicon, shipped with the package, serves all physics deployments for now,
  the vocabulary of rare-event searches included (decided 2027-01-02). Separate tables per
  deployment come with the next generation of the wiki.

### 2.8 Code version 2 of `physics` (2027-01-02)

The original dropped what it could not read, and some formulas left no token at all: `$HH$`,
`$pp$`, `$CP$`, `$dE/dx$`, and every upright name with a script, such as `$\mathrm{CaWO_4}$`
and `$\mathrm{e^+e^-}$`. Version 2 follows two rules: a formula loses no name, and a symbol
gives the same token in a formula and in text.

| Written | Token | Rule |
|---|---|---|
| `$HH$`, `$C\!P$`, `$1S$` | `hh`, `cp`, `1s` | letters and digits that stand together without scripts are a name, as in text; they are words, not symbols (2.4) |
| `$b$` quark | `b` | a letter alone in a formula is noise, unless it is the whole formula |
| `$\mathrm{CaWO_4}$`, `CaWO$_4$`, `$Al_{2}O_{3}$` | `cawo4`, `al2o3` | a compound, as `CaWO4` in text |
| `$^{210}$Pb`, `$^{210}\mathrm{Pb}$` | `210pb` | an isotope; not a raised number before an initial (`$^{12}$B. Author`) |
| `$\mathrm{e^+e^-}$`, `$e^-e^+$` | `epem` | the content of a font command is read like the rest |
| `$\Lambda_c^+$`, `Λc+`, `$D^{*+}$`, `D*+` | `lambdac`, `dstar` | a sign beside a subscript or a star is dropped, as text mostly does; a 0 is kept (`D*0`, `B0s`) |
| `K_S^0`, `D^{*+}` in text | `k0sx`, `dstar` | two scripts, or a star, also without dollar signs |
| `$\sqrt{s_{\mathrm{NN}}}$`, `√sNN` | `sqrtsnn` | not `√s` |
| `$\gamma\gamma$`, `γγ` | `gammagamma` | the same Greek letter twice |
| `$\bar{B}_s^0$` | `bbar`, `b0sx` | also found without the bar |
| `$\vec{p}_{\mathrm{T}}$`, `${\it p}_{\rm T}$` | `pt` | braces that only group are ignored |

A Unicode minus in a superscript is a minus; the original read it as a plus. `J/ψ`, `0νββ`,
`2νββ`, `dE/dx`, `Z′` and `W′` are vocabulary: aliases in the lexicon.

**Known limits.** Letters joined by an operator stay noise (`$b\to u$`, `$E/p$`). `WW` and
`W+W−` are two terms. Words are not unified with symbols: "neutrinoless double beta decay"
does not meet `0νββ`, which is the work of the vector leg.

**Updating.** The code version is part of `normaliser_version`, so the release with version 2
makes every index built with `physics` outdated: its lexical leg finds nothing until
`index:rebuild`, which recomputes the lexical data only (3.5). The new lexicon registers
itself as the next version of `physics` at start-up (2.6), and `index.lexicon` has to name
it. Change the setting with the update, so that one rebuild does both.

## 3. The index of a collection

### 3.1 Purpose

The index is everything derived from a collection's documents to make them searchable:
chunks, vectors and lexical data, and the settings that decide them. Every collection has
exactly one. It can be recomputed from the stored documents at any time.

Comparing chunkers, embedding models or normalisers, and going back to an earlier state,
are done with a copy of the database (3.7), not with several indexes side by side.

**Service settings and collection settings (decided 2027-01-01).** What
makes scores comparable is set once for the service, in the configuration (`index.*`,
14.4): the embedding model, the normaliser with its lexicon, and the lexical backend. So a
search over several collections has one ranking (13.6). A collection chooses only its
chunker, and whether it has vectors at all. Each collection still has its own index and
its own vector table: a search limited to a small collection does not have to step over
the vectors of the others, and one collection is rebuilt or deleted without touching them.
Until 0.7 all of these were chosen per collection, and fusion was by rank alone.

### 3.2 Definition

| Field | Meaning |
|---|---|
| `chunker`, `chunker_options`, `chunker_version` | the chunker plugin, its options with defaults filled in, and the version string that covers both (12.2) |
| `embed_model`, `embed_fingerprint`, `embed_dim` | the embedding model, its fingerprint and full model entry (14.3), and the vector dimension; all three `null` for a lexical-only index |
| `normaliser`, `normaliser_version`, `lexicon` | the lexical normaliser and the exact lexicon version it uses (section 2) |
| `lexical_backend` | `tsvector` or `pg_textsearch` (section 6), never `auto` |

The chunker is the collection's choice. The other fields record the service's settings the
index was built with, and say whether it is still up to date with them (3.3).

A lexical-only index has chunks and lexical data but no vectors; the vector leg skips it,
and a document in it is complete when it is `lexical` (10.3).

Documents are not part of the index: the Markdown, its metadata, outline and line
numbering are stored once and survive every rebuild.

Everything that changes the stored or embedded text of a chunk, including any context
added to it (12.8), is part of the chunker and its version; nothing outside these fields
may change it (8.7).

Query expansion and reranking are not part of the index. They change nothing that is
stored and remain per-request switches.

### 3.3 Creation and reporting

- `POST /collections` creates the index in the same transaction, from the service
  settings (`index.embedding`, `index.normaliser`, `index.lexicon`,
  `index.lexical_backend`) and the default chunker (`index.defaults`). With
  `embedding: null`, the default of the built-in configuration, every index is
  lexical-only. A collection that needs another chunker or no vectors is rebuilt so (3.5)
  while it is empty, which is immediate.
- The server resolves the settings once and stores the result: the chunker options with
  defaults filled in and the `chunker_version` (12.2), the model's fingerprint and full
  entry (14.3), the exact lexicon version, and `auto` as the backend detected now (6.2).
  Later configuration changes never alter an existing index; only a rebuild does.
- **Outdated indexes.** An index whose recorded model fingerprint, normaliser version,
  lexicon version or lexical backend is not the service's is *outdated*: after a change of
  the configuration, or from a version that allowed such differences. The service starts
  and logs a warning with the collections; `GET /collections/{c}/index` lists the differing
  fields in `outdated` (empty: up to date). A rebuild with an empty body brings it up to
  date. Until then:
  - with another fingerprint it is left out of the vector leg, as its vectors cannot be
    compared with the query's (`vector_unavailable`);
  - with another normaliser or lexicon it is searched with its own, so that it matches, and
    a note says that its lexical scores are only roughly comparable;
  - with another lexical backend it is left out of the lexical leg, with a note.
- It refuses (422) an unknown chunker, model, normaliser or lexicon, invalid chunker
  options, a model whose input limit the chunks cannot fit (12.8), and a dimension above
  pgvector's HNSW limit for `index.vector_type` (3.6).
- Collections of one service may have different chunkers. A search over several uses the
  index of each and ranks their chunks together (13.6).
- `GET /collections/{c}/index` (`read`) returns the settings, the document counts per
  state (10.3), the lexical statistics (6.5) and, for a worker, the stored model entry
  (10.4). Every search response and `/info` report the settings of the indexes that
  answered (chunker version, fingerprint, normaliser version), so an evaluation run
  records exactly what it measured.

### 3.4 Identifiers

- Document ids are the ingest ids (section on corpus) and do not depend on the index.
- Page numbers come from the document and do not depend on the index.
- A chunk id is derived from the document id, the document `version` (its content
  hash), the chunker version and the chunk sequence number (9.2). The document id is
  part of it because two documents of a collection may have the same text, and their
  chunks must not share ids. It is stable across re-ingests and across rebuilds that
  keep the chunker, and differs between chunkers. Comparisons between two databases with
  different chunkers are therefore made at document or page level, not by chunk id.

### 3.5 Rebuilding

`POST /collections/{c}/index:rebuild` (`admin`) changes the settings and recomputes what
depends on them. Body, all fields optional:

```
{
  "chunker": "markdown",
  "chunker_options": {"max_chars": 3000},
  "vectors": true,                     // false: lexical-only
  "fill": "server"                     // "server" (default) or "none"
}
```

- **Settings.** An omitted field keeps its stored value. The service settings are always
  taken from the current configuration, and the chunker is resolved against the current
  code. An empty body therefore brings an index up to date after a chunker upgrade or a
  change of the service's model, normaliser, lexicon or backend. The fields `embedding`,
  `normaliser`, `lexicon` and `lexical_backend` of earlier versions are refused (422) with
  the name of the configuration key that replaces them. `chunker_options` replaces the
  whole set: options it does not name get the chunker's defaults, as they all do when another chunker is named without options. When nothing differs, the call does nothing and returns
  `"changed": false`.
- **Only what the change invalidates is removed**, in one transaction with the new
  settings, and the queue (10.3) fills in what is missing:

  | Changed | Removed | Search meanwhile |
  |---|---|---|
  | embedding only | vectors | lexical search unaffected; the vector leg finds a document again as its vectors arrive |
  | normaliser, lexicon or lexical backend only | lexical data, BM25 statistics | vector search unaffected; the lexical leg finds a document again when its lexical data is rebuilt |
  | chunker or its options | chunks, vectors and lexical data; served chunk ids go to `chunk_history` | a document is found again as it is processed |

  Changes of the first two kinds together remove both vectors and lexical data and keep
  the chunks. A new embedding model gets an empty vector table of its dimension with a new HNSW
  index (9.2).
  Chunks of a version still being built, and of the older version it was to replace, are
  removed in every case, so that no document serves a mixture; it starts again from the
  stored text.
- **`fill`.** With `server` the service does all the work from the stored documents; no
  client is needed. With `none` it leaves chunking and embedding to a worker (10.4), for
  bulk work or for models only a GPU host runs. Lexical data of chunks that are kept is
  always rebuilt by the server, since it needs no model.
- **Never mixed.** Vectors of two fingerprints cannot meet: the old ones are gone before
  the first new one is stored, a batch with the old fingerprint or chunker version is
  rejected (10.4), and queue work claimed before the rebuild is discarded when it
  finishes. The index row counts its rebuilds (`revision`): queue work and searches compare
  it with the one they began with, so a query vector of the old model is not compared with
  new vectors either; that search reports no vector hits and says why. Writers take a
  shared lock on the row, always after the document's, and the rebuild an exclusive one
  (the order of all locks: 10.2).
- **Searches during the rebuild's own transaction.** It works on chunks and document
  states first and replaces the vectors last, since that locks the vector table until the
  commit. The table is kept: emptied, and its column and HNSW index changed to the new
  dimension. Dropping it would lock `chunks` too, for the foreign key, and so stop every
  search of every collection; only a change to `embedding: null` does that, for the moment
  of the commit. The vector leg locks its table in shared mode before it compares
  `revision`, so nothing changes under it. When it does not get the lock within half a
  second, or the table is gone, it reports no vector hits as above, and the lexical
  results stand.
- **Search is degraded until the rebuild completes**, as the table says, and there is no
  way back except another rebuild or a backup. The response says how many documents are
  affected; `GET /collections/{c}/index` shows the progress. When a gap is not
  acceptable, rebuild a copy and switch to it (3.7).

### 3.6 Storage

For the DELPHI corpus a 1024-dimensional index is about 600 MB of vectors plus an HNSW
index of similar size; a 768-dimensional one about three quarters of that. Vectors are
stored as `halfvec` by default (supported by pgvector, including HNSW), which halves both.

pgvector's HNSW index takes at most 2,000 dimensions for `vector` and 4,000 for
`halfvec`, so a model above the limit of the configured `index.vector_type` is refused.
The HNSW index is created with the vector table and filled as vectors arrive. Building it
once after a bulk load instead is faster and a possible optimisation, to be measured
before it changes the rebuild.

### 3.7 Backup, restore and comparing settings

The service has no backup function of its own. All its state is in one database schema
(9.4), so PostgreSQL's `pg_dump` and `pg_restore` are the backup, run by whoever operates
the database. The recipe is `docs/how-to/back-up-and-restore.md`; the rules are:

- **Backup.** `pg_dump --format=custom --schema=<database.schema>` is a consistent
  snapshot while the service runs. It holds documents, chunks, vectors and settings, so a
  restore needs no model call. HNSW indexes are not in the dump as data; the restore
  builds them again, which takes most of its time.
- **Restore into another database**, never over the live one: a restore also takes
  documents, grants and tokens back to the time of the dump. The target needs the
  extensions of 9.4 first, since a dump of one schema does not include them. A dump of an
  older schema version is brought up to date by `pg-retrieve migrate`; a newer one than
  the code knows is refused (9.4).
- **A dump is as confidential as the database.** It contains the text of restricted
  documents, names and email addresses, and token hashes. A restored copy accepts every
  token that was valid at the time of the dump, including ones revoked since.
- **Configuration is not in the dump.** The service on the copy needs a model entry with
  the fingerprint the index stores, or its vector leg is unavailable (14.3).

**Comparing settings.** Restore a backup into a second database, run a second instance of
the service on it, and rebuild its collections with the settings to test. The evaluation
sends the same requests to both URLs and records both `/info` responses. The second
instance can be small and is removed afterwards. For chunker experiments a
collection with a sample of the documents is often enough, and needs no second instance;
another model or normaliser always needs one.

**Changing the model of the service.** All its collections are rebuilt, each with an empty
`index:rebuild`. In place, a collection is found by keywords only until its vectors are
there. With a large corpus this is better done on a copy, followed by a switch, which also
serves to change one large collection without a gap:

1. back up, restore into a second database, start a second instance on it with the new
   configuration, rebuild there;
2. run the ingestion chain against the copy: `diff` (10.5) finds the documents changed
   since the backup. Changes of grants, tokens and collections since then are not carried
   over and must be repeated;
3. point the service at the new database and keep the old one until the new one has
   proved itself. Going back is pointing at the old one.

### 3.8 Decisions taken

- **One index per collection (decided 2026-12-23).** Replaces the named indexes of
  2026-11-16, with their default, their `building`, `ready` and `retired` states and the
  `index` parameter of search and reading. Their two uses, comparing settings and
  changing a model without a gap, are rare operations by an administrator, and a copy of
  the database serves both without every client seeing the concept. The price is a
  second instance while comparing, and degraded search during a rebuild in place.
- No backup command in the service: `pg_dump` does it, and the service would need
  storage it does not have (decided 2026-12-23).
- **One embedding model per service (decided 2027-01-01).** Replaces settings that belonged
  to each index, so that collections of different settings could share a service. That
  forced the fusion of several collections by rank alone, where the best chunk of every
  collection counts the same however badly it fits. No deployment used different models on
  purpose. The normaliser, lexicon and lexical backend follow for the same reason. The
  price: groups that need different models need two instances, and a change of the model
  is a rebuild of everything.
- One vector table per index stays: with one model, merging the best of each table gives
  the order of a single table, and a filter on a small collection cannot starve the
  HNSW scan.
- Query expansion and reranking stay per-request switches outside the index.
- Kept from 2026-12-02: chunk ids include the document id; filling with chunk batches
  needs `write`, changing the settings `admin`; the server fills from the stored
  documents unless `fill: "none"`; an index stores its resolved settings and never
  follows later configuration changes.
- **Upgrade to service settings.** No schema change and no new vectors: an index whose
  recorded settings equal the service's is up to date at once. The old keys under
  `index.defaults` are refused at start-up with a message naming the new ones.
- **Migration to one index.** A new numbered file (9.4) drops `indexes.name`, `indexes.status` and
  `collections.default_index_id` and makes `indexes.collection_id` unique. It stops with
  the names of the collections that have more than one index, instead of choosing one:
  the administrator deletes the extra ones with the old version first. Everything in a
  collection with a single index is kept. The file is `0002_one_index.sql`.

## 4. MCP server

### 4.1 Purpose and scope

The MCP server lets agents find and read documents.
Finding is `search`. Reading is a first-class use: an agent gets an outline of a document, then reads it section by
section, and cites what it read. This is the workflow the DELPHI agents already use with
qmd (wiki page with a table of contents and line ranges, then `get` with a line range).
Documents average 68 k characters and theses run to hundreds of chunks, so every read is
bounded.

The server is a thin layer over the library core, with the same access checks as the
HTTP API (section 1.5). What an agent may do on a collection follows only from its
principal's roles, through users and groups, and from its token's ceiling: `read` allows
the reading tools. The core MCP server is read-only; document writes over MCP are a
pg-retrieve-wiki tool, which calls the core's write API (8.5). There are no special
collection kinds. Bulk ingest, index rebuilds and grants stay on the HTTP API and the
CLI, never on MCP.

### 4.2 Transports and authentication

- **Streamable HTTP**, mounted in the service at `mcp.path` (default `/mcp`). The bearer
  token from the request identifies the principal through the same providers as the HTTP
  API (1.3); without a valid one the endpoint answers 401 before any MCP message is
  read. `Host` and `Origin` are validated against `mcp.allowed_hosts` and
  `mcp.allowed_origins`, as qmd does against DNS rebinding; empty lists switch the check
  off, which is safe because every request needs the bearer token anyway. The transport
  is stateless with JSON responses: no MCP session lives in a replica, so any replica
  can answer any request (CLAUDE.md "no local state"). The read-only tools need no
  server-to-client messages, which is what stateful sessions would add.
- **stdio**, started as `pg-retrieve mcp`, for local agent harnesses. It talks to a
  remote service over HTTP with the token from `PG_RETRIEVE_TOKEN` and the URL from
  `PG_RETRIEVE_URL`. It never opens the database itself.

A token minted with a role ceiling and collection pattern (section 1.3) is the normal
way to give an agent access: for example read-only on `delphi/*`, expiring. Where pg-retrieve-wiki
lets agents write, an agent that should write gets a token whose ceiling is
`write`, ideally on a narrower pattern than its read access. This is also the main
defence against prompt injection from documents the agent reads: an agent can only damage
what its token can write.

### 4.3 Server instructions

The MCP `instructions` field carries the reading workflow, so every client gets it
without a project file:

- Start with `search` or `list_documents`; treat hits and snippets as leads, not facts.
- Call `outline` before reading a long document; read sections or line ranges with
  `get_document`, not whole documents.
- Write separate `lex` (keywords, exact terms, symbols) and `vec` (a natural-language
  sentence) queries; use `query` only for a plain question.
- Cite as `[[<doc_id>]]` with section, lines or pages, exactly as returned.

Enabled packages append their own instructions (section 8). Lines about tools that are
not registered are left out, so the instructions never point at a tool the server
lacks.

The text is generic. Guidance for one collection comes from its profile and is
returned by `list_collections`, never added here (7.5). Per-deployment additions (for DELPHI: the collection descriptions,
id formats, the preference for journal versions) come from config, so the DELPHI
specifics never sit in code: `mcp.instructions` is appended to the generic text.

**Instructions by caller (decided 2027-01-01).** `mcp.instructions` reaches everyone with a
valid token, so it must not name a collection that some of them cannot read: the name alone
tells that it exists, and agents try to search it. What is said about one collection goes to
`mcp.collection_instructions`, a map from a collection name, or a prefix such as `delphi/*`,
to a text.

- A text is sent only to a caller who can read a collection that its key matches, as a list
  after `mcp.instructions`, each with its key, in the order of the configuration.
- It is made for every `initialize` and `server/discover` from the caller's rights at that
  moment. A session keeps what it got; the tools check the rights on every call.
- A text may not name other collections that its readers may not know. The service cannot
  check that.
- An operator writes these texts. The `guidance` of a profile (7.5), written by a collection
  admin, still stays out.

### 4.4 Tools

All tools take only collections the principal can read; others behave as nonexistent.
Every response that contains document text carries the citation fields of 4.6. Where
restricted text is enabled, the text of restricted documents is limited by caller
(1.13).
Enabled packages add tools and fields to `outline` (section 8).

**`list_collections`** — the readable collections with description, document count,
the index settings, the filterable metadata fields
with example values (qmd's `metadata` discovery), and the profile's `guidance` (7.5).
No parameters.

**`search`**

| Parameter | Type | Meaning |
|---|---|---|
| `query` | string | a plain question; expanded by the configured backend unless `lex` or `vec` is given |
| `lex` | list of strings | lexical queries, no expansion |
| `vec` | list of strings | vector queries, no expansion |
| `hyde` | string | optional hypothetical passage for the vector leg |
| `collections` | list | names or prefixes (`delphi/*`); default all readable |
| `filters` | object | metadata filters: `year`, `kind`, `language`, `topics`, `detectors`, ... (field list from `list_collections`) |
| `mode` | enum | `lex`, `vec`, `hybrid` (default) |
| `rerank` | bool | default from config |
| `limit` | int | default 10, max 50 |
| `max_per_doc` | int | default 3 (13.9) |

The evaluation switches of 13.1 (`expand`, `expand_hits`, `lex_ranker`, `explain`) and
the parameters `fields` and `text` of 11.3 are accepted too; the tool description says
to leave the switches unset. The tool returns the body of `POST /search` (11.3, 13.9) as
structured content, so the two cannot drift; an error is a tool error whose text starts
with the error code of 11.1 (`invalid_filter: ...`).

At least one of `query`, `lex`, `vec` is required. Each hit returns the chunk id, document
id, title, collection, heading path, line range, page range, a snippet, and the score
components (`bm25`, `vector`, `rrf`, `rerank`). The response gives the index settings used and
whether expansion and reranking ran. The score components are named as in 13.9 (`lex`
with its ranker, `vector`, `rrf`, `rerank`, `final`).

**`list_documents`** — browse without a query. Parameters `collections`, `filters`,
`sort` (`year`, `title`), `limit`, `cursor`. Returns id, title, year, kind, language,
one-line summary when a card exists.

**`outline`** — the entry point for reading. Parameter `doc_id`.
Returns:

- the frontmatter metadata and the card summary when present;
- the heading tree, each node with its number when the document has one, title, level,
  line range, page range, character count, and the chunk ids it spans;
- total lines, characters and pages.

The heading tree is computed at ingest by the same heading pass the chunker uses, so
section boundaries in the outline and chunk provenance agree.

**`get_document`** — bounded reads of the Markdown. Parameter `doc_id` plus at most one
range selector:

| Selector | Example | Meaning |
|---|---|---|
| `lines` | `{"from": 220, "count": 80}` | a line range |
| `section` | `"4.2"` or `["Results", "Systematic errors"]` | a section by number or heading path, with its subsections |
| `pages` | `{"from": 12, "to": 13}` | the text on those PDF pages (once page markers exist; error otherwise) |

The text is returned as stored. A document id may be given as an alias (7.4). With pg-retrieve-wiki
enabled, embeds are rendered on read through the `render` hook (8.3); line numbers stay
those of the stored file.

Without a selector, the whole document is returned if it is below the cap. Every read is
capped at `mcp.max_chars` (default 12,000). A truncated read ends at a line boundary and
returns `next` (the selector for the following range), so an agent can continue without
arithmetic. Lines are returned with their line numbers, so a citation can point inside
the range.

**`get_chunk`** — one chunk by id, with its text, provenance, and the ids of the previous
and next chunk, so an agent can read around a search hit.

### 4.5 Resources

Each readable document is also an MCP resource, for clients that attach documents rather
than call tools:

- URI `pg-retrieve://<collection>/<doc_id>`, for example
  `pg-retrieve://delphi/notes/delphi-1995-012-phys-487`.
- Resource templates with the selectors of `get_document`:
  `...?lines=220-299`, `...?section=4.2`, `...?pages=12-13`, under the same cap.
- `resources/list` is paginated and limited to readable collections. Subscriptions are
  not supported; the corpus changes by ingest, not live.

### 4.6 Citation and provenance fields

Every piece of returned text carries `collection`, `doc_id`, `title`, `version`, `lines`
(first and last line number), `pages` (first and last page, or `null` when unknown, never
guessed; where the map has unknown stretches, the narrowest range certain to contain the
text, 9.2), `heading_path`, and, for chunks, `chunk_id`. `outline` also returns
the provenance of the document: how it arrived (ingest or API write), created and updated
by which principal and token label, when, and, for documents written through
pg-retrieve-wiki, their declared `sources`. Search hits carry
the same provenance in short form, so a reader can tell a written note from an ingested
paper without the service knowing which is which. Line numbers count lines of the
stored Markdown file including its frontmatter, as qmd's `get` does, so line citations
already in the DELPHI wiki remain valid.

### 4.7 Limits and errors

- Per-call caps: `limit` on search and listing, `max_chars` on reads. Rate limiting per
  principal is configurable, off by default for reads.
- A document or collection the principal cannot read returns the same error as one that
  does not exist.
- A `pages` selector without page data, or a section that does not exist, returns an
  error that says what is available (the outline's section numbers).
- Expansion or rerank failures do not fail the call; the response says the stage was
  skipped, as in section 5 of the retrieval design.

### 4.8 Decisions taken

- The core MCP server is read-only; the MCP write tools belong to pg-retrieve-wiki, over the
  core's single-document write API (8.5) (decided 2026-11-27; on 2026-11-25 they were
  moved out of the core into an in-repo extension, and decided 2026-11-17 before that). There are no collection kinds such as source or derived: the service stays
  generic, and a deployment expresses such distinctions through collections and grants.
- Bulk ingest, index rebuilds and grants are not exposed over MCP.
- Reading is bounded by a character cap with an explicit `next` selector, rather than
  trusting agents to request sensible ranges.
- Line numbers include the frontmatter, for compatibility with qmd and the DELPHI wiki.
- The stdio server is a client of the HTTP service, so there is one place that holds
  database credentials.

### 4.9 Reading tools, made precise

Written 2026-12-02 for the implementation; the HTTP endpoints of 11.2 return the same
bodies as these tools (11.7).

- **Which document.** `outline` and `get_document` take `doc_id` (an id or an alias,
  7.4) and an optional `collection`. Without it the id is looked up in every readable
  collection; an id found in several is the error `ambiguous`, listing them. Search hits
  carry the collection, so an agent following a hit can always pass it.
- **Line ranges.** `lines` is `{"from": n, "count": c}` or `{"from": n, "to": m}`, 1-based
  and inclusive, over the lines of the stored file including its frontmatter (4.6). A
  range past the end is cut to the end; a `from` past the end is an error naming
  `total_lines`.
- **Sections.** `section` is a number (`"4.2"`, matched with or without a trailing dot)
  or a heading path (a list of titles from the top, compared case-insensitively after
  trimming, with or without the section number: `2 Results` or `Results`). A string that is not a number of the outline is tried as a one-element
  path when exactly one heading has that title. A section includes its subsections. A
  miss is an error that lists the section numbers, or the top-level titles when the
  document has no numbers (4.7).
  Models often send the number as a JSON number (`4.2`, `5`), which is accepted too. As
  JSON does not tell `4.1` from `4.10`, it stands for every section number with that value:
  if the document has both, the read is refused as `invalid` and asks for text.
  They also put numbers in a list. An element of a path may therefore be a number instead of a
  title (`["7", "7.2"]`), and a list of one element that is no path is read like the element
  alone (`["7.2.2"]`). A read returns one section: a list of several numbers that is no path
  (`["7.2.2", "8.5"]`) is refused as `invalid` and asks for one section per call.
- **Pages.** `pages` is `{"from": p, "to": q}`. The range is the text from the start of
  page `p` to the start of page `q + 1` (or the end), widened to whole lines. Where a
  boundary falls in an unknown stretch (9.2), the range is widened to include the whole
  stretch, so it holds all text that may be on those pages. A document without a `pages`
  map (10.7), or a range whose bounds are both unknown, gives the error `no_pages`.
- **Cap.** A read returns at most `max_chars` characters of the stored text (default
  `mcp.max_chars`, 12,000; the HTTP parameter may lower it, never raise it beyond
  1,000,000), ending at a line boundary. When the selection is longer, the response
  carries `next`, a `lines` selector for the rest of the selection, and `truncated:
  true`. A single line longer than the cap is cut at the cap and marked `line_cut:
  true`; `next` then starts at the following line. A read always returns at least one
  line.
- **Without a selector** `get_document` reads from line 1 under the cap. The HTTP
  `GET /collections/{c}/documents/{ref}` without a selector or `max_chars` keeps
  returning the whole document with its metadata, which ingest clients and packages use.
- **Numbered text.** The MCP tool returns the text with each line prefixed by its number
  and a tab (`220\t...`), so a citation can point inside the range; the HTTP endpoint
  does so with `numbered=true` (default false). The cap counts the stored text, not the
  prefixes. Besides the structured content, the tool's text content is the body without
  `text` as compact JSON, followed by the numbered text as a block of its own, so a
  model reads the document unescaped.
- **Response of a read.** The citation fields of 4.6 (`collection`, `doc_id`, `title`,
  `version`, `lines` as read, `pages` of those lines or `null`, `heading_path` at the
  first line), `total_lines`, `text`, `truncated`, `next`.
- **Outline.** Computed by the chunker's structure pass with its default options when a
  document is written, and stored with the document version (`documents.outline`, 9.2),
  so it is independent of the index. Each node has `number` (or `null`), `title`,
  `level`, `lines`, `pages` (or `null`), `chars` (its length including subsections) and
  `children`. Text before the first heading, after the frontmatter, is a node with
  `title` `null` and level 0 when it is not blank. The chunk ids are those of the
  served version (9.3) whose span overlaps the node's
  own text before its first subsection, so a chunk appears under the section it reads,
  not under every ancestor. Besides the tree: `metadata` (lists longer than 10 items
  are cut to 10 and reported as `{"first": [...], "count": n}`), `aliases`,
  `skipped_aliases` when there are any (7.4), `summary` (7.5), `total_lines`,
  `total_chars`, `total_pages`, and the
  provenance `origin`, `created_by`, `created_at`, `updated_by`, `updated_at` (principal
  names). Token labels are not stored with documents and are not reported.
- **`get_chunk`** takes `chunk_id`, optional `fields` and `text` (`full`,
  default, or `snippet`: the first `search.snippet_chars` of the chunk). It looks the id
  up in the readable collections, among the served versions. The response has the
  citation fields with `chunk_id`, the
  chunk's text from the stored Markdown as in 13.9, `prev` and `next` (the neighbouring
  chunk ids in the same version, or `null`) and the requested `fields`; for a
  restricted document and a caller without full text, the limited snippet of 1.13. An id
  found only in `chunk_history` of a readable collection is the error `superseded` (HTTP
  410) with the document id, the version it came from, the current `version` and the
  lines it covered (11.4); otherwise `not_found`.
- **`list_documents`** takes `collections`, `filters` (7.3, as in search), `sort`,
  `fields`, `limit` (default 20, at most 100) and `cursor`. `sort` is `doc_id` (default),
  `title` or a declared `int`, `date` or `keyword` field, with a leading `-` for
  descending; documents without the field sort last; ties go to collection and doc id.
  Each entry has `collection`, `doc_id`, `title`, `summary` when the profile names one,
  and `fields`: the requested ones, or else those of the profile's `listing.fields`
  (7.5), or else none. The cursor is opaque and continues the same request; a changed
  collection between pages may shift entries by a few, which an agent browsing can
  accept.
- **`list_collections`** returns per readable collection: `name`, `description`,
  `role`, `documents` (count), `index` (its settings, 3.2),
  `fields` (each declared field with its type and examples: the 5 most frequent values
  of keyword fields, the range of int and date fields, none for text and persons), the
  alias schemes, and `guidance` (7.5).
- **Errors** are tool errors whose text starts with the error code (4.4), as for search.
- **Resources** (4.5). A document is `pg-retrieve://<collection>/<ref>`, where `ref` is a
  doc id or an alias (7.4) and the collection is the longest readable collection name
  that the path starts with, so collection names and DOIs may both contain `/`. The
  template is `pg-retrieve://{+path}{?lines,section,pages}` with `lines=220-299`,
  `section=4.2` (a number or a heading title) and `pages=12-13`. A read returns the
  selected stored text as `text/markdown`, without line numbers, under `mcp.max_chars`,
  through the same function as `get_document`. A truncated read ends with a comment
  line `<!-- pg-retrieve: lines a-b of n; continue with ?lines=b+1-c -->`, since a
  resource has no field for `next`. `resources/list` lists the readable documents by
  collection and doc id, 100 per page with a cursor, each with its URI, the doc id as
  name, the title, the summary (7.5) as description, and the MIME type. A missing or
  unreadable document is the protocol error for invalid parameters, other errors carry
  the error code of 11.1 in their message.
- **stdio.** `pg-retrieve mcp` takes the service URL from `PG_RETRIEVE_URL` (or `--url`)
  and the token from `PG_RETRIEVE_TOKEN` only, never from an argument, so it does not
  show in process lists. It is a proxy: it connects to the service's MCP endpoint
  (`--path`, default `/mcp`) with the bearer token, takes over the server's
  instructions, and forwards `tools/list`, `tools/call`, `resources/list`,
  `resources/templates/list` and `resources/read` unchanged, so its tools and resources
  are always those of the service it talks to. It writes nothing but MCP messages to
  stdout; diagnostics go to stderr. Forwarding the trace context (15.2) follows with the
  telemetry work.

## 5. Figures, tables and equations in the chunker

### 5.1 Purpose

Figures, tables and equations make up a large part of the converted text, and how the
chunker treats them affects retrieval. This section fixes the default treatment. Making
them addressable or embeddable is not part of the core; pg-retrieve-wiki adds element
records for them.

Measured on the DELPHI corpus (2026-11-18):

| Part | Count | Share of text | Notes |
|---|---|---|---|
| figures | 52,737 image references in 3,191 documents | none (links only) | captions are text next to the image; Docling JSON links caption and page |
| tables | 47,292 | 18.6% | median 210 characters, 1% above 10 k; 60% mostly numeric; about 10% have only empty cells; only 30% have a "Table N" caption nearby; scanned tables are often garbled |
| display equations | 67,824 | 3.3% | one `$$...$$` line each, often with an equation number |
| inline math | 704,000 spans | in prose | part of the sentences around them |

### 5.2 Chunker defaults

How each part is indexed is a chunker option, so it is part of the index settings (section 3)
and an evaluation can compare variants (3.7). The exact rules and thresholds are in 12.7. Defaults:

- **Figures:** the image link is removed from the chunk text; the caption stays in the
  surrounding text chunk.
- **Tables:** a table goes into its own chunk with its caption and header row, and is
  split by rows with the header repeated when it exceeds the chunk size. Small tables
  stay in the text chunk. A quality check (share of empty cells, garbled numbers) flags
  broken tables, which are not indexed.
- **Equations:** stay inline in the text chunk. Their symbols reach the lexical leg
  through the normaliser (section 2); the vector leg sees them as part of the prose.

Table chunks carry `part: table` so search can include or exclude them. The Markdown
keeps every part in place, so reading a document is unchanged.

### 5.3 Decisions taken

- Figure, table and equation handling is a chunker option, so it can be
  evaluated.
- Element records, keys and embeds for these parts belong to pg-retrieve-wiki
  (decided 2026-11-27).

## 6. Lexical backends

### 6.1 Purpose

The lexical leg must rank like BM25 on a managed PostgreSQL that has no BM25 extension.
`ts_rank_cd` counts and positions query terms but has no inverse document frequency: a
common word weighs as much as a rare detector name or decay channel. `pg_textsearch`
provides BM25 but needs `shared_preload_libraries`, which DBOD does not offer today
(see `docs/cern-infrastructure.md`). This section adds BM25 computed in plain SQL over the
tsvector that the default backend stores anyway, so the three rankings can be compared
before anyone asks a database service for an extension.

### 6.2 Backends and rankers

Two things are separate: what is stored (per index) and how it is ranked (per request).

| Storage (per index) | Ranker | Notes |
|---|---|---|
| `tsvector` | `ts_rank_cd` | built-in, no statistics needed |
| `tsvector` | `bm25` | BM25 in SQL over the same tsvector (6.4) |
| `pg_textsearch` | `bm25` | the extension's own index and scoring |

- The index records its lexical storage, next to the normaliser (section 3.2). It is set
  at creation or rebuild from `lexical_backend` in the index settings, with `auto` choosing
  `pg_textsearch` when the extension is installed and `tsvector` otherwise.
- On `tsvector` storage the ranker is a per-request switch, `lex_ranker`, with the
  default from `lexical.ranker` (initially `ts_rank_cd`). Switching needs no rebuild,
  so an evaluation can compare both on identical data.
- Results report the lexical score with the ranker that produced it.

### 6.3 Stored data for `tsvector`

Per chunk, built at ingest from the normaliser output with the two-part split of 2.4:

- `tsv tsvector`, with a GIN index. Chunks of all indexes share one table, so the GIN
  index is on `(index_id, tsv)` through `btree_gin`.
- `lex_len integer`: the number of lexeme positions in `tsv`, the document length for
  BM25. Counted the same way as term frequency, so the two are consistent.

Per index, for the `bm25` ranker:

```
lex_term_stats(index_id, lexeme, df)              -- chunks containing the lexeme
lex_index_stats(index_id, n_chunks, avg_len, refreshed_at)
```

Both are filled from `ts_stat` over the index's chunks, one full scan. They are
approximate by design: BM25 is insensitive to small drift in `df`, `N` and `avgdl`.

### 6.4 BM25 query

1. Normalise the lexical query and turn it into lexemes with the same two-part split as
   the documents. Duplicates are kept as query term frequency, which is then ignored
   (each distinct term counts once, as in common BM25 implementations).
2. Candidates: chunks of the index with `tsv @@` the OR of the lexemes, restricted by
   the request's collections and metadata filters in the same statement.
3. Candidate cap: when the summed `df` of the query terms exceeds
   `lexical.bm25.max_candidates` (default 20000), only the rarer terms (ascending `df`,
   until the sum fits) form the candidate predicate. All terms are still scored. A query
   made only of very common terms falls back to the full OR with the cap as a `LIMIT`
   after a `ts_rank_cd` pre-order.
4. Score each candidate with `unnest(tsv)`, where term frequency is the number of
   positions of the lexeme:

   ```
   score = Σ_terms  idf · tf · (k1 + 1) / (tf + k1 · (1 − b + b · lex_len / avg_len))
   idf   = ln(1 + (N − df + 0.5) / (df + 0.5))
   ```

   `k1` (default 1.2) and `b` (default 0.75) come from configuration. The `idf` form is
   the one that never goes negative. A lexeme missing from `lex_term_stats` (added since
   the last refresh) counts with `df = 1`.
5. Order by score, return the top `n` for fusion.

**Several collections (decided 2027-01-01).** `N`, `df` and `avg_len` are
those of all collections of the request together: the sums of `n_chunks` and of `df` per
lexeme, and the mean length weighted by `n_chunks`, over their indexes. A rare word then
weighs the same everywhere, and the scores can be put in one order. Only the collections
searched count, so a score says nothing about one the caller cannot read; the same chunk
may have another score in a search of another scope. A collection without statistics yet is
scored with those of the others; only when none has any does the request fall back to
`ts_rank_cd` (6.5), which uses no statistics and is comparable as it is. Both cases are in
the response's `notes`. The candidate cap (step 3) uses each collection's own `df`, since it
bounds the work of one statement; without statistics, the common `df`.

Phrases and exclusions in the lexical query are constraints on the candidate set, not
part of the score; their syntax is in 13.3.

Known limits of the tsvector representation: at most 256 positions per lexeme, positions
capped at 16383, and 1 MB per tsvector. With chunks of about 900 tokens none of these is
reached.

### 6.5 Statistics refresh

- Refreshed for an index when it has none, and after writes to it, debounced
  to at most once per `lexical.bm25.refresh_interval` (default 10 minutes). The refresh
  runs in the service, not through `pg_cron`, so nothing depends on an extension.
- A refresh replaces the index's rows in one transaction; searches see either the old
  or the new statistics.
- While an index has no statistics yet (new, or its lexical data was rebuilt), it is scored
  with those of the other collections searched; without any, the `bm25` ranker falls back to
  `ts_rank_cd`. The result says so (6.4).

**Settled when implementing (2026-12-05).**

- **Which chunks.** Statistics count the chunks each index serves (9.3), not versions
  still being built or already replaced: `df` from `ts_stat` over the served chunks,
  `n_chunks` their count and `avg_len` their mean `lex_len`.
- **When.** Every replica runs a statistics task that wakes every
  `lexical.bm25.check_interval_s` (default 30; 0 switches the task off). An index on
  `tsvector` storage is refreshed when it has served chunks but no statistics, or when
  its served documents changed since the last refresh and that refresh is older than
  `lexical.bm25.refresh_interval_s`. "Changed" compares a basis stored with the
  statistics: the number of the index's `document_index_state` rows with a served
  version and their latest `updated_at`, so deletions count too. Replicas take a
  transaction-level advisory lock per index and skip an index another replica is
  refreshing. A refresh runs with the statement timeout
  `lexical.bm25.refresh_timeout_s` (default 600).
- **By hand.** `POST /collections/{c}/index:refresh-stats` (`write`) refreshes
  at once, for an evaluation right after a bulk load. `GET .../index` reports
  `lex_stats` (`n_chunks`, `avg_len`, `refreshed_at`), or `null` before the first
  refresh.
- **Field weights.** The tsvector's weights (A for the heading line, C and D for the
  body, 6.3) are ignored by BM25: every position counts once in `tf` and `lex_len`, as
  in plain BM25. Whether a heading boost (a BM25F-style weight) helps is for the
  evaluation; `ts_rank_cd` keeps using the weights.
- **Query lexemes** are those of the scored part of the lexical query (13.3: the terms,
  or the words of the phrases when there are no terms), made by `to_tsvector` with the
  same two configurations as the stored text, so they equal the stored lexemes.
- **The cap** works on the query's own `df` values, looked up before the search
  statement: lexemes ascending by `df` are taken while their sum stays within
  `max_candidates`; if not even the rarest fits, the candidates are the full query
  ordered by `ts_rank_cd` with the cap as `LIMIT`. Phrases and exclusions constrain
  the candidates in every case.
- `df` larger than `n_chunks` (statistics older than the data) is clamped to
  `n_chunks`, so `idf` never goes below 0.
- The response's `lex_stats_at` maps each collection whose lexical lists used `bm25` to
  the `refreshed_at` of its index's statistics; collections without statistics are absent,
  and so are all when `ts_rank_cd` ranked.

### 6.6 Performance and the case for pg_textsearch

The cost of 6.4 grows with the candidate set, because every candidate's tsvector is
unnested and scored, where `pg_textsearch` can stop early inside its index. For about
150k chunks the expected latency is tens to a few hundred milliseconds; this is measured
on the reference instance before the ranker becomes a default.

The evaluation repository compares `ts_rank_cd`, `bm25` (SQL) and fused results. A request
to a database service for `pg_textsearch` is made when that comparison shows either that
BM25 ranking matters and the SQL version is too slow, or that the SQL version is good
enough and no request is needed. A posting table (one row per lexeme and chunk) is not
planned: at this corpus size it is tens of millions of rows for little gain over 6.4.

### 6.7 Decisions taken

- BM25 in SQL is a ranker on the `tsvector` storage, selectable per request, not a
  third storage backend (decided 2026-11-19).
- The DBOD ticket for `pg_textsearch` is held until the comparison in 6.6 has numbers
  (decided 2026-11-19).

## 7. Metadata, profiles and aliases

### 7.1 Purpose and boundary

pg-retrieve must stay as generic as qmd: collections of Markdown documents, with nothing
in the schema that only one domain needs. Documents in every domain still carry metadata
and have other names (a DOI, a report number, a note's slug). The core models exactly
these two things:

- **Metadata**: the document's frontmatter, with filterable fields declared by a profile.
- **Aliases**: other names of a document, `scheme:value`, usable wherever a document id
  is accepted.

Everything domain-specific (which frontmatter fields matter, which alias schemes exist
and how they are normalised) is data in a **profile** (7.2), as the physics vocabulary is
data in a lexicon (2.6). Appendix A is the scientific profile used for DELPHI. Links
between documents, document elements and embeds are in pg-retrieve-wiki.

A corpus without metadata or aliases leaves the tables empty and loses nothing else.

### 7.2 Profiles

A profile is a JSON object:

```
{
  "fields":    { "<name>": {"type": "...", "from": "<path>"}, ... },      // 7.3
  "aliases":   { "<scheme>": {"from": "<path>", "normalise": [...]}, ... },// 7.4
  "search":    { "expand_prompt": "<name>", "guidance": "<text>" },     // optional, 7.5
  "listing":   { "fields": ["<field>", ...], "summary": "<path>" },     // optional, 7.5
  "wiki":      { ... }   // optional, read only by pg-retrieve-wiki
}
```

- Profiles are stored and managed exactly like lexicons (2.6): named, versioned,
  immutable versions with a content hash, owned by a collection or by the service, with
  the same endpoints under `/profiles` and `/collections/{c}/profiles`. Regex
  normalisation steps are accepted only in service profiles.
- Built-in service profiles: `generic` (fields `title`, `tags`, `date`; no alias
  schemes) and `scientific` (appendix A).
- Parts the core does not know, such as `wiki`, are stored with the profile and
  ignored by the core. They are validated by the package that owns them when it is
  enabled.
- A collection names one profile version (`profile`, default `generic@latest`, resolved
  when the collection is created). Changing it needs `admin`.
- Metadata and aliases belong to documents, not to the index, so a profile change needs no
  rebuild. The server re-derives filter values and aliases from the stored frontmatter
  in the background; the collection reports progress, and filters use the old values
  until it completes. Until the service has background jobs, the re-derivation runs in
  the request (`PATCH /collections/{c}` with `profile`), in one transaction: a change
  that would give any document a profile error is refused with 422
  and the list of problems, and nothing changes. Conflicts of derived aliases are
  warnings here too (7.4), returned as `warnings`: an alias goes to the document that was
  given it, else to its present holder, else to the first by `doc_id`. Two documents given
  aliases that the new profile makes equal are a problem, as in a write. The change locks
  the collection's row first, which every write of a document holds shared: it waits for
  writes in progress, and later ones derive with the new profile, so no document keeps
  fields of the old one.
- **Profile validation** (decided 2026-11-29): `fields` maps names
  (`[a-z][a-z0-9_]*`) to a `type` from 7.3 and an optional `from` path; `aliases` maps
  schemes to a `from` path and `normalise` steps from 7.4, `replace:` only in service
  profiles and with a regex that compiles and a replacement that fits it. `search` and
  `listing` hold only the keys of 7.5, with the types given there. Other top-level parts
  are kept unchecked.
  Profiles are stored, versioned, referenced and uploaded exactly as lexicons (2.6), with
  the same idempotent upload; the built-ins are registered at start-up as service
  profiles. A version a collection uses cannot be deleted.

### 7.3 Metadata and filters

- A document's metadata is its frontmatter plus any `metadata` object in the ingest
  payload, stored as JSON with the document. The raw frontmatter is always kept.
- The profile declares the filterable fields. `from` is a path into the metadata
  (`year`, `card.topics`), defaulting to the field name. Types:

| Type | Filter semantics |
|---|---|
| `keyword` | equality, or any of a list |
| `keyword[]` | the document's list contains any (or all, with `all: true`) of the values |
| `int`, `date` | equality, list, or range `{"from": .., "to": ..}` |
| `person[]` | list of names; matches case- and accent-insensitively on surname, with optional initials (`Hamacher`, `Hamacher K`) |
| `text` | case-insensitive substring; for titles and short fields only |

- Every list field also accepts a length filter (`{"max_len": 100}`), so for example
  documents with very long author lists can be excluded without a dedicated parameter.
- **Syntax (decided 2026-12-02).** `filters` is an object of field names (and `alias`).
  A scalar is equality, for list fields "contains"; a list is any of its values; an
  object names operations: `any`, `all` and `max_len` for list fields, `from` and `to`
  (inclusive, either optional) for `int` and `date`. A `text` filter is one string,
  matched as a case-insensitive substring. `alias` is `scheme:value` or a list of them,
  normalised by the profiles in scope as a write would be. Values are converted as
  writes convert them (10.2). All filters must hold.

  ```
  {"year": {"from": 1990, "to": 1995}, "kind": ["note", "thesis"],
   "topics": {"all": ["b physics", "lifetimes"]}, "authors": {"max_len": 100},
   "title": "lifetime", "alias": "doi:10.1016/0370-2693(95)00001-x"}
  ```

  A field that no collection in scope declares, or that two declare with different
  types, is a 422. A collection whose profile does not declare a filtered field
  contributes no documents.
- **Person names (decided 2026-12-05).** A `person[]` filter takes names as a scalar, a
  list (any), or `any`/`all`, like `keyword[]`. Stored names and filter values are
  reduced to the same key, `surname|initials`:
  - Accents are removed (Unicode decomposition without combining marks) and case is
    folded; dots and hyphens separate initials.
  - `Surname, Given names` splits at the comma. Otherwise the words are read in order:
    a word ending in a dot, a single letter, or up to three capitals (`KH`) is an
    initial, so `Li` and `Wu` stay surnames. Initials first
    (`K. Hamacher`, `J.-P. Dupont`) or last (`Hamacher K`) leave the other words as the
    surname; without initials (`Klaus Hamacher`) the last word is the surname and the
    others are given names.
  - The surname in the key is its last word, so `S. van der Meer`, `van der Meer, S.`
    and a filter `Meer` or `van der Meer` all meet. The initials are the first letters
    of the given names or initials, in order (`J.-P. Dupont` gives `jp`).
  - A filter matches a stored name when the stored key starts with the filter's key:
    `Hamacher` matches every Hamacher, `Hamacher K` the ones whose initials start with
    `k`. A filter value with no surname is a 422.
  The keys are derived at write and on a profile change, in their own column
  (`documents.person_keys`, field name to keys), so `fields` keeps the names as given.
- Undeclared metadata is returned in `outline` but cannot be filtered.
- `list_collections` reports each collection's declared fields with types and example
  values (section 4.4).
- Storage: one `metadata jsonb` column with a GIN index, plus the derived filter values.
  At this corpus size filters on documents are cheap; per-field indexes are not needed.
- Filters restrict both legs before ranking; the vector leg uses the iterative HNSW scan
  when a filter is active.

### 7.4 Aliases

```
document_aliases(doc_id, scheme, value)  UNIQUE (collection_id, scheme, value)
```

- A document has its id plus any number of aliases `scheme:value` derived by the profile
  from the metadata (`"doi": {"from": "doi", "normalise": ["lower"]}`) or supplied in the
  ingest payload.
- Normalisation steps are a fixed list: `lower`, `upper`, `trim`, `collapse_space`,
  `strip_prefix:<text>`, and in service profiles `replace:<regex>:<replacement>`. The
  same steps are applied to an alias given in a request before matching.
- Aliases are unique per scheme within a collection, not across collections: the same
  DOI may be held by a public paper and an internal draft in two collections. A lookup
  that matches documents in several readable collections returns the candidates instead of
  choosing one.
- **Conflicts (decided 2026-12-23).** When another document of the collection already
  holds an alias, what happens depends on where the alias came from:
  - *Derived from the metadata:* the document is stored without that alias, and the
    response carries a warning naming the alias and its holder. Catalogue data has
    errors, and one wrong number must not keep a document out.
  - *Given in the payload:* the write is rejected (422), as the client named it on
    purpose. An alias that is both derived and given counts as given.

  The holder keeps the alias; the service does not judge who is right. The document
  records what it had to leave out (the table `skipped_aliases`), and `outline` returns
  it. When the holder is deleted or no longer has the alias, the same transaction gives it
  to the first document, by `doc_id`, that left it out, so correcting the wrong record is
  enough. That document gets a change-feed row of its own (10.6). Finding duplicates before posting, and correcting them, is the ingestion
  chain's task.
- Aliases are addressable: `get_document`, `outline` and the document resources accept
  `scheme:value` wherever a document id is accepted.
- Aliases are visible only through readable documents.

### 7.5 Search and MCP

- **Filters** in `search` and `list_documents` are the profile's declared fields (7.3),
  including list-length filters, plus `alias` (`scheme:value`).
- **`outline`** includes the metadata (long lists truncated with their length) and the
  aliases.
- **The syntax of 7.3 is in the description of `filters`** of both tools, with an example:
  agents guess operators of other systems (`gte`) when only the fields are named.
- The HTTP API accepts the same filters and alias lookups.

**Per-collection wording (decided 2026-11-29, resolving 8.8 item 12).** DELPHI needs
physics wording and MBI institute wording in one service, so the optional `search` part
of the profile carries it:

- `expand_prompt` names a prompt from the service configuration (14.5) for query
  expansion over this collection. Prompts stay configuration, so their text is reviewed
  with the deployment and their version reaches caches and the config hash; the profile
  only chooses one. A name that the configuration does not define is reported by
  `list_collections` and treated as unset.
- `guidance` is plain text for agents (at most 2,000 characters): id formats, which
  version of a document to prefer, what the collection holds. `list_collections` returns
  it with the collection. It is not added to the MCP server instructions (4.3), because a
  collection admin writes it and it must reach only readers of that collection, labelled
  as belonging to it.
- A search whose collections name the same prompt expands with it; collections that
  disagree, or name none, use `search.expand.prompt`. The response states the prompt
  name and version used (13.3).

**Listings (decided 2026-12-02).** The optional `listing` part says what
`list_documents` shows without a `fields` request: `fields`, declared field names, and
`summary`, a metadata path (as `from` in 7.3) to a one-line description, cut to 300
characters at a word boundary. The `scientific` profile lists `year`, `kind` and
`languages` and takes the summary from `card.summary` (appendix A).

### 7.6 Decisions taken

- The core models only metadata and aliases; everything domain-specific is a profile,
  managed like lexicons (decided 2026-11-19, replacing a draft with persons, identifiers
  and references as tables).
- Person identities across documents are not modelled; authors are a filterable metadata
  field.
- Aliases stay in the core for lookup and filtering; resolving links between documents
  is pg-retrieve-wiki's job (decided 2026-11-27).
- A conflict of an alias derived from metadata is a warning, not an error (decided
  2026-12-23). Found with the DELPHI corpus: INSPIRE lists `SLAC-PUB-14301` on two
  editions of one report, and the second was refused.
- The profile has a core part (`fields`, `aliases`) and optional parts owned by external
  packages, such as `wiki`, that only they read (decided 2026-11-27).

## 8. Extensions and external packages

### 8.1 Purpose

The core is a hybrid search service: it ingests, indexes, searches and reads documents.
Anything beyond that, starting with the wiki layer, lives in a separate package with its
own repository, release cycle, schema and tests, so that a deployment that only needs
search carries none of its tables, tools or costs, and the wiki layer can change
without touching the core.

### 8.2 Principles

- **The core never imports an external package.** A package depends on the core's public
  contract (8.5) only.
- **One database, one schema per package.** The core owns its schema. A package creates
  and migrates only its own (`wiki.*` for pg-retrieve-wiki) and never alters core tables. It
  reads core data through the library API or HTTP/MCP, not by joining across schemas. A
  small read-only public view is the one accepted exception, agreed per case.
- **Two ways to run a package.** As a separate client of the HTTP API and MCP (needs no
  hooks, but cannot change what search or `get_document` return), or in the service
  process, registered through the Python entry point group `pg_retrieve.extensions` and
  enabled by name in config (`extensions: [wiki]`, default empty). Only the in-process
  form uses the hook points below.
- Each package owns a named part of the profile (7.2) and validates it.
- `/info` lists the enabled packages with their versions, and the config hash covers
  their settings, so an evaluation run records them.
- The core test suite runs with no package enabled.

### 8.3 Hook points

For in-process packages.

| Hook | Called | Used by pg-retrieve-wiki for |
|---|---|---|
| `after_store(doc, batch)` | after a document is stored, in the same transaction | link extraction, element validation, target re-resolution |
| `after_delete(doc)` | after a document is deleted, in the same transaction | dropping elements, re-resolving incoming links |
| `validate(batch)` | before a batch is stored; may reject it with a list of problems | payload elements and links |
| `outline_fields(doc, reader)` | when `outline` is built | elements and link counts |
| `render(doc, text, reader, options)` | when `get_document` or a resource returns text | embeds; must keep line numbers |
| `expand_hits(hits, reader)` | after fusion, before rerank, only when a request asks for it | graph expansion along links |
| `routes()`, `mcp_tools()`, `instructions()` | at startup | its HTTP routes, MCP tools and server instructions |
| `profile_changed(collection)` | after a profile change, in the background | re-validation and re-resolution |

Every hook that returns data receives the reader and must apply the core's access rules
(1.5): it may only return data from documents the reader can read. A failing hook in a
read path does not fail the read; the response says the package was skipped.

### 8.4 What the core does not provide

Typed links, document elements, embeds, backlinks, staleness, person or entity tables and
rendering of relations. The core stores `doc_id`s, text, metadata and provenance; what
documents mean to each other is the package's business.

### 8.5 Contract for external packages

What pg-retrieve-wiki and similar packages may rely on:

- **Stable `doc_id`** per document, surviving re-ingest (3).
- **`version`** of a document: a content hash, returned by every read and write.
- **Span addressing** independent of chunking: lines, sections and pages (4), never chunk
  ids. Chunks are derived data, and a rebuild (3.5) may replace them.
- **Read by id** with the reader's access applied (library, HTTP, MCP).
- **Single-document write and delete** in collections where the caller has `write`: the
  library and HTTP API replace a document with a `version` check (a stale version fails
  and returns the current one) and record provenance (1, 4.6). This is the same ingest
  path as bulk ingest, one document at a time.
- **Arbitrary metadata** per document, indexed according to the collection's profile.
- Section 8.3 hooks, for in-process packages.

Not yet specified, and needed before pg-retrieve-wiki can be built (8.8).

### 8.6 Companion packages and deployment packages

Besides pg-retrieve-wiki (8.1 to 8.5), more kinds of package build on the core:

- **`pg-retrieve-agent`** (scaffolded 2026-12-24, with a draft specification of its own,
  `docs/spec.md` in that repository, which is authoritative for the agent; what follows
  is a summary): the general agent loop. It holds the tools (over the
  core's MCP and HTTP interfaces), deterministic context clearing with stubs and
  pinning, conversation state, and an output guard that limits verbatim quotation of
  restricted sources by the `rights` of each hit. Each agent configuration appears as a
  model (for example `amaldi`) in `/v1/models`. Two interfaces, both with a bearer
  token:
  - the **OpenAI Responses API** (`/v1/responses`), the main interface. It is designed
    for this case: the conversation is kept on the server and continued by reference
    (`previous_response_id`, conversations), tools, including MCP servers, run on the
    server, and the stream carries typed events for tool calls, reasoning, text and
    annotations. Citations (document, pages, chunk ids) are annotations; pins and the
    guard's interventions are events. `pg-retrieve-chat` and the evaluation use this
    interface, so there is no protocol of our own. Only the subset the agent needs is
    implemented (text input, streaming, continuation, tool and annotation events), and
    it is documented;
  - **Chat Completions** (`/v1/chat/completions`), a compatibility layer for clients that
    know nothing else (older UIs, scripts). It is stateless: the agent takes the history
    the client sends, reduces older turns to stubs by the same rules, sends tool steps
    as reasoning text and citations as Markdown links, and rejects client-defined
    `tools`, since the agent's tools are its own.

  The agent therefore owns the context: thinning it, pinning, and which MCP servers and
  tools the model sees. The guard and the access checks apply whichever client is used.
  Which parts of the Responses API third-party clients support is still to be checked.
  Framework for the loop: PydanticAI (decided 2026-12-24 in the agent's spec). The core
  uses no RAG framework: its value is the SQL of sections 6 and 13, which such
  frameworks do not provide. Everything corpus-specific
  (collection descriptions, system prompt, guard policy) is configuration from a
  deployment package.
- **`pg-retrieve-chat`** (planned): the general chat UI. It signs the user in through
  OIDC, lists conversations, and shows answers streamed from the agent's native
  interface, with Markdown, LaTeX, visible tool steps and clickable citations. It has no
  agent logic and no access to the core except through the agent. Branding is
  configuration.
- **Identity through the chain.** The agent never has identities of its own. It accepts
  the bearer token the client sent (a pg-retrieve token or a JWT from a configured
  issuer, 1.3) and passes the same token on to the core, so the core applies the user's
  own rights. A JWT passed on must name pg-retrieve as an audience, and the UI refreshes
  it for long sessions. To read restricted text in full for the user, the agent adds its
  own `full_text` token in a second header (1.13); it still gains no collection. Neither package needs the in-process hooks.
- **Source packages**: generic ingestion chains for one kind of source, configured by a
  deployment package (8.6.1).
- **Deployment packages**, below.

pg-retrieve stays general. Everything specific to one corpus or institution lives in a
**deployment package**, a separate repository that depends on pg-retrieve and holds no
core code:

| Package | For | Status |
|---|---|---|
| `pg-retrieve-delphi` (AMALDI) | the DELPHI Knowledge Base | scaffolded; the reference deployment |
| `pg-retrieve-mbi` | the institute information system: papers, the institute website, internal sites | scaffolded (papers) |

AMALDI is the name of the DELPHI deployment as a whole: `pg-retrieve-delphi` configuring
pg-retrieve, pg-retrieve-wiki, pg-retrieve-agent and pg-retrieve-chat.

A deployment package contains:

- **Configuration**: example env file, endpoints, model names, collections and grants,
  extension list (for example pg-retrieve-wiki). CERN or institute values are defaults here, never
  in the core.
- **Profiles and lexicons** (7.2, 2.6): the metadata fields, aliases and normaliser
  vocabulary of its corpus. The scientific profile and its DELPHI mapping (appendix A)
  are the first of these and move to `pg-retrieve-delphi`.
- **Its own ingestion chain**: reads the source (for DELPHI the EOS Markdown tree, cards
  and Docling JSON; for MBI whatever the information system provides), maps it to
  documents, metadata and, where it has them, page provenance, and posts them through the
  core's ingest API or CLI. The chain is an API client: it needs `write` on the target
  collection, and only the service holds database credentials. The core knows nothing of
  the source formats.
- Optionally, container build files that layer these on the core image, and deployment
  documentation for its platform.

Rules: a package may depend on the core's public contract (8.5) only; the core never
names a package; two packages can share one service instance (separate collections,
profiles and grants) or run as separate instances. Evaluation stays in its own
repository (CLAUDE.md).

#### 8.6.1 Source packages

A source package is an ingestion chain for one kind of source that is the same for every
corpus. It holds code and no corpus: a deployment package supplies its configuration
(sites, queries, collections, schedules, secrets) and runs its jobs (10.8). Like every
ingestion chain it is an API client with `write` on its collections.

| Package | Source | Status |
|---|---|---|
| `pg-retrieve-web` | websites, public or behind a sign-in | planned |
| `pg-retrieve-inspire` | papers selected by an INSPIRE-HEP query or identifier list, with metadata refresh and arXiv versions | proposed; the MBI chain is its first draft |

**`pg-retrieve-web`.** Turns the pages of configured sites into documents and keeps them
current.

- **Configuration per site**: start URLs or a sitemap, include and exclude URL patterns,
  the target collection, the default `rights`, an optional sign-in (below), a request
  rate and a user agent naming the deployment.
- **Fetching** is the package's own: it reads the sitemap and fetches only pages whose
  `lastmod` changed, and otherwise uses conditional requests (`ETag`,
  `If-Modified-Since`), so a daily run transfers little. It honours `robots.txt`.
- **Extraction** of the main content to Markdown uses a library without a browser
  (candidate: Trafilatura), given the fetched HTML. Pages that need JavaScript to render
  are out of scope until a site needs them.
- **Documents**: one per page. `doc_id` is derived from the canonical URL (scheme and
  host dropped, path normalised); the frontmatter carries the URL, title, language, page
  date and fetch time; `source` holds the URL, so a client links to the live page as the
  original. Pages are reported without page numbers.
- **Sign-in**: a site may need credentials, given to the job as a secret (a session
  cookie, a header, or a service account for the site's API). Protected pages go to a
  separate collection whose read grants match who may see them on the site (1); they are
  never written to a public collection. For platforms with an API (wikis, document
  management), reading the API is preferred to scraping their pages.
- **Access by agreement only.** The package never works around bot protection (a
  challenge page, a block of unknown clients). A site behind one is crawled only after
  the site owner allows it, by an allowlisted address or a secret header, or provides an
  export instead.
- **Removal**: a page answering 404 or 410 is deleted from the collection; a page that
  failed for any other reason is kept. A run that could not read the sitemap prunes
  nothing (10.8).
- **Outbound**: the job sends requests only to the configured sites; page text goes only
  to the service.

### 8.7 Decisions taken

- The wiki layer is not part of this repository: it is the separate package pg-retrieve-wiki
  (decided 2026-11-27, replacing the in-repo knowledge extension of 2026-11-25), so that
  the core can be deployed as plain hybrid search.
- Typed links with attributes, elements and embeds are stored in pg-retrieve-wiki's schema, not in
  core tables. Access is checked per reader by pg-retrieve-wiki through the core's access rules.
- The chat frontend and agent loop are general packages configured by deployment
  packages; they are not part of the core and not DELPHI-specific (decided 2026-11-27).
  The packages are named `pg-retrieve-<role>`.
- The agent loop and the UI are two packages, `pg-retrieve-agent` with an
  OpenAI Responses API as its main interface and Chat Completions for compatibility,
  and `pg-retrieve-chat` as the UI on the Responses API (decided 2026-11-29). The agent passes the caller's own token to the core; there is no
  token exchange and no trusted identity header between them.
- Corpus-specific configuration, profiles, lexicons and ingestion chains live in
  deployment packages (`pg-retrieve-delphi`, `pg-retrieve-mbi`), not in the core (decided
  2026-11-27).
- Ingestion of a kind of source that recurs across corpora (websites, INSPIRE-HEP) is a
  generic source package configured by deployment packages, not code in each deployment
  package (decided 2026-11-28). The web source never bypasses bot protection.
- The packages send document text only to the configured model endpoint, like the core
  (CLAUDE.md "Licensing"); this includes the chat package's language model.
- The core's write API is single-document put and delete with a version check; MCP write
  tools are pg-retrieve-wiki's. pg-retrieve-wiki does not use this API (8.9); it
  serves the plain-search user of review S1 and other clients.
- Graph expansion is a hook point in the search pipeline, so that pg-retrieve-wiki can
  improve retrieval without the core knowing about links.
- There is no `chunk_context` hook (decided 2026-11-29, resolving 8.8 item 5). Whatever
  changes the text that is embedded or indexed belongs to the chunker, so its version is
  in `chunker_version` and a change means a rebuild (3.5). Context that only travels
  with a hit is document metadata, returned with `fields` (11.3). Keeping hook output out
  of indexed text means a package upgrade or a renamed parent topic never makes an index
  stale behind its fingerprint.

### 8.8 Open points in the contract

Found in the review of 2026-11-27. Each needs a decision and a place in the spec.

1. **Whole-document write is not specified.** 8.5 promises single-document put and delete
   with a `version` check, but 1.6 only defines the chunk-batch endpoint, where the
   client chunks and may embed. A put that takes Markdown, chunks and embeds on the
   server, and returns the new `version`, belongs in the ingest section, still to write.
2. **Visibility API for packages.** Link status is computed per reader and a hidden target
   must look like a missing one (knowledge 7). A package needs a call that takes a reader
   and document ids, and returns which are readable, across collections, without
   revealing the others.
3. **Alias and id resolution.** Resolving a reference needs a core call from alias or id
   (7.4) to documents, across collections, filtered by 2.
4. **Change feed.** A package running as a separate client has no `after_store` hook.
   It needs a way to learn that documents changed or were deleted: a poll on
   `updated_at` and `version`, or a webhook.
5. ~~**`chunk_context` and the index fingerprint.**~~ **Decided 2026-11-29:** the hook is
   dropped; embedded context is a chunker option, other context is metadata (8.7).
6. **`expand_hits` and evaluation.** It needs a per-request switch and its own score
   component, like the other stages, so the evaluation can compare with and without it.
7. **Page provenance.** Resolved 2026-11-29: the core takes a `pages` map, markers are
   a client-side convention (10.7), and the Docling JSON fallback belongs to the
   deployment package (A.3).
8. **Hit metadata and full text** (review G2, G3): `search` and `get_chunk` should return
   named profile fields (licence, source URL) and optionally the full chunk text.
9. **Superseded chunks** (G4): a chunk id that no longer exists must return a
   "superseded" error with the current document `version`.
10. **Deletions** (G8): a mirror mode that deletes documents absent from the manifest.
11. ~~Two writers (G9)~~ **Decided 2026-11-28:** for a wiki kept in Git, Git is the only
    writer to the index; see 8.9.
12. ~~**Per-collection query expansion and instructions** (G12), and several group
    providers at once (G13).~~ **Decided:** G13 by 1.4 (sources per issuer, unioned and
    prefixed), G12 on 2026-11-29 by the profile's `search` part (7.5).
13. ~~**Identity of the chat server** (G6).~~ **Decided 2026-11-29 (8.7):** the agent passes
    the caller's own token (a pg-retrieve token, or a JWT whose audience includes
    pg-retrieve) to the core; no token exchange, no trusted header.

The scenario walk-through behind items 8 to 13 is in `docs/design-review-2026-11-27.md`.

Resolved on 2026-11-28 by sections 9 to 11 and 13: items 1 (10.2), 2 and 3 (11.5), 4
(10.6), 6 (13.7), 8 (11.3), 9 (11.4) and 10 (10.5); on 2026-11-29 items 5 (8.7), 7 (10.7),
12 (7.5, 1.4) and 13 (8.7). Nothing in this list is open.

### 8.9 The wiki write path (decided 2026-11-28)

Binding for pg-retrieve-wiki; the core only provides what 8.5 lists.

- **Git is the single writer.** A wiki kept in Git (the DELPHI case) reaches the index
  only through ingest. Agents and users never write its pages to the database. An edit is
  a proposal: a branch and merge request in GitLab. After the merge, CI ingests the
  changed pages, so the index, the links and the public site follow Git. Rollback is
  `git revert` through a merge request.
- **One write backend**, `git-mr`, with the Git host behind a small interface (GitLab
  first). Review is a policy per path, not a second backend: a collection may auto-merge
  every proposal when CI passes and still has Git for history, attribution, revert and
  audit. There is no database-only write path in pg-retrieve-wiki; one can be added behind
  the same interface if a deployment without Git ever needs it.
- **Links are text.** Authors and agents write links in the Markdown, with kind and
  attributes inline (`[[id#section]]{.kind attr=value}`). Link rows in SQL (`links`,
  `link_targets`) are derived from that text on every ingest and from payload links of the
  ingestion chain. They are a rebuildable cache and are never edited. Backlinks are always
  derived. A symmetric relation is declared as an inverse pair in the profile and written
  on one side only.
- **Checking.** A stateless call, `/collections/{c}/check`, takes page texts and reports
  unresolved targets, ambiguous or empty element selections and attributes that do not
  fit the kind, without storing anything. `propose_edit` runs it and returns the problems
  to the agent before the merge request opens. CI runs it on every merge request, on the
  whole wiki when a page is deleted or renamed, and nightly on `main` (an issue, not a
  block). Renames use `git mv` plus the old id as an alias (7.4). The check uses a token
  that reads all collections, so per-reader link status is not linted.
- **Review in the UI** (pg-retrieve-chat). A proposal is a card with the rendered diff,
  rationale, CI result and status (from a GitLab webhook or polling). Reviewers have a
  queue with Approve, Request changes and Comment, calling the GitLab API. A history of
  merged requests with Revert (itself a merge request).
- **Identity.** Chat and GitLab both use CERN SSO; the account name from the OIDC claim
  maps to the GitLab user, verified through the GitLab API. Each user connects GitLab once
  through OAuth; merge requests, comments and approvals use the user's own token, so
  GitLab's rules (author cannot approve, `CODEOWNERS`) apply. A bot account may only open
  proposals as a fallback and never approves. GitLab decides who may approve; reading
  rights stay with pg-retrieve's groups. Unverified at CERN: OAuth applications on GitLab,
  webhooks reaching the PaaS, branch creation by a bot (check, then record in
  `docs/cern-infrastructure.md`).
- **Tools the agent has**: `propose_edit(path, new_text, rationale)`, the search and read
  tools, and ready-to-paste anchors from `outline` (`doc#4.2`, `doc#result:key`). Values
  are quoted with selection links (type and field values), not element ids. The editing
  skill carries the syntax, the profile's link kinds and attributes, and examples. There
  are no `wiki_link` or `wiki_unlink` tools in v1.
- **Review capacity** is the limit. Trust levels: CI-guarded auto-merge for typos and
  "see also" links by trusted agents; a human for anything that changes a quoted result
  or a conclusion; batching of small edits. Editors are named in `CODEOWNERS`; whether
  one may merge their own request is undecided.

## 9. Documents and chunks

### 9.1 Purpose

The data model under the other sections: how a document is stored once per collection,
how chunks, vectors and lexical data hang off an index (3), and what identifies a
version. Written 2026-11-28; everything here is "decided here, change if wrong".

### 9.2 Tables

```
documents(id, collection_id, doc_id, title, text, frontmatter jsonb, metadata jsonb,
          version, metadata_hash, source jsonb NULL, pages jsonb NULL,
          n_lines, n_chars, n_pages NULL, outline jsonb,      -- outline: 4.9
          origin {ingest,api}, created_by, created_at, updated_by, updated_at,
          UNIQUE (collection_id, doc_id))
document_aliases(document_id, scheme, value)             -- 7.4
skipped_aliases(document_id, scheme, value)              -- 7.4: derived, held by another
document_index_state(document_id, index_id, version NULL, state, error,
                     queued, server_fill, attempts, lease_until NULL, n_chunks NULL, truncated,
                     updated_at,
                     PRIMARY KEY (document_id, index_id))
chunks(id, index_id, document_id, doc_version, seq, chunk_id, part, text,
       heading_path text[], char_start, char_end, line_start, line_end,
       page_start NULL, page_end NULL, tokens, tsv, lex_len,
       UNIQUE (index_id, chunk_id), UNIQUE (index_id, document_id, doc_version, seq))
chunk_vectors_<index_id>(chunk_row_id PRIMARY KEY, embedding halfvec(<dim>))
chunk_history(index_id, chunk_id, doc_id, version, line_start, line_end, superseded_at)
document_changes(seq bigserial PRIMARY KEY, collection_id, doc_id, version NULL,
                 op {put,delete}, at)
```

- **`text`** is the Markdown file as stored, frontmatter included, with line endings
  normalised to `\n` and without a byte order mark at the start. Line numbers count its lines (4.6).
- **`version`** is the SHA-256 of `text` in hex. It changes when the text or the
  frontmatter changes. `metadata_hash` is the SHA-256 of the canonical JSON (sorted keys,
  no whitespace, UTF-8) of the payload objects `metadata`, `aliases`, `pages` and `source`
  (absent ones as `null`), so a card update changes it without changing `version`, and a
  client can compute it without parsing frontmatter. A shared client library provides
  `content_hash(text)` and `payload_hash(...)`, which normalise the text and
  serialise exactly as the server does, so a client's manifest hashes equal the server's.
- **`frontmatter`** is the parsed YAML header (raw text stays in `text`). A header that
  does not parse is not an error: `frontmatter` is empty and the response carries a
  warning.
- **`metadata`** is `frontmatter` with the ingest payload's `metadata` object merged over
  it, key by key at the top level; the payload wins. Profile fields and aliases are
  derived from it (7).
- **`source`** is an optional object naming where the document came from (for example the
  PDF location, or the Git path and commit). It is stored and returned, never
  dereferenced by the service.
- **`pages`** maps characters to PDF pages: a list of `{"page": 12, "start": 3120}` with
  `start` a character offset into `text`, ascending, supplied by the client. `NULL` means
  unknown. The core does not know how a corpus produces it; page markers in the
  Markdown (10.7) or a Docling JSON (A.3) are the ingestion chain's business.
- **Unknown stretches** (decided 2026-12-20). An entry may have `"page": null`: the
  text from its `start` to the next entry is on a page the client could not determine.
  Its page is then bounded by its neighbours: at least the last known page before it,
  and below the next known page after it (at most that page minus one). Such a stretch
  at the start of the text has no lower bound, and one at the end no upper bound, so
  there the page is unknown. A client that found most pages but not all sends the
  pages it found and marks the rest unknown, rather than sending no map or putting the
  text on a neighbouring page.
- **Pages of a chunk.** `page_start` is the lowest page the chunk's first character can be
  on, `page_end` the highest page its last character can be on; both `NULL` when `pages`
  is `NULL` or either bound is unknown. With known pages only, these are the pages of
  the first and last character, as before. An unknown stretch widens the range so that
  it contains the text, never narrows it to a guess: a chunk in the stretch between
  pages 11 and 13 has pages 11 to 12.
- **`indexes`** has one row per collection with the resolved settings (3.3) and `revision`,
  the number of rebuilds plus one (3.5).
- **`chunks`** of all indexes share one table (6.3). `part` is `text` or `table` (5.2).
  `doc_version` is the version the chunk was cut from.
- **Chunk id.** `chunk_id` is derived from the document's `doc_id` and `version`, the
  index's `chunker_version` and `seq` (3.4), as `c` plus the first 20 hex digits of the
  SHA-256 of the canonical JSON array `[doc_id, version, chunker_version, seq]` (no
  whitespace, UTF-8). A JSON array rather than a joined string, because `doc_id` may
  contain `:`. It is unique within an index, also for two documents with the same text.
- **`document_index_state`** holds, per document, the served version, the
  progress of the current one (10.3), and the embedding queue: `queued` (the server has
  work to do for it), `server_fill` (false after a rebuild with `fill: "none"`: that work
  is only the lexical data of kept chunks, 3.5), `attempts`, `lease_until` (a claim or a retry delay) and
  `n_chunks` (the count announced by chunk batches, 10.4), and `truncated` (chunks of
  the current version counted as truncated, 12.8).
- **Vectors** live in one table per index, created with the index and emptied when a
  rebuild changes the embedding model (3.5). The dimension is part of the column type: `chunk_vectors_<index_id>` with a `halfvec` or `vector` column
  (config `index.vector_type`, default `halfvec`) and an HNSW index with cosine distance.
  The service needs `CREATE` rights in its own schema, not superuser rights.
- **`chunk_history`** records, for chunks that a new version or a rebuild with another
  chunker has replaced, the document,
  the old version and the lines they covered, kept for `chunks.history_days` (default
  30). It lets `get_chunk` answer a stale id helpfully (11.4).
- **`document_changes`** is the change feed (10.6).

### 9.3 Visibility of versions

A document has one current `version`. The index serves chunks of the version recorded in
`document_index_state`, so a new version's chunks can be built while the old
ones still answer (10.3). Searches, `get_chunk` and `outline` read through that state.

- **The served version** is `document_index_state.version`. Every leg selects chunks with
  `chunks.doc_version = document_index_state.version`, never by `documents.version`.
- **A new document** gets its served version as soon as it is `lexical`, so lexical search
  finds it before its vectors are complete.
- **A replaced document** keeps serving the old version until the new one is `ready`, or
  `lexical` in a lexical-only index. The switch is one transaction: it sets the served
  version, records the old chunks in `chunk_history`, and deletes them with their vectors.
- **The vector leg** joins the index's vector table, so chunks without a vector never
  match: a new document that is only `lexical` is skipped until its vectors arrive.
- **A newer version during a build.** When a document is written again while a version
  that was never served is still being built, that version's chunks and vectors are
  deleted (not recorded in `chunk_history`, as nobody saw them), and the new one is
  built from the start.
- **`state`, `error` and `n_chunks`** always describe `documents.version`, the current
  version, which may differ from the served one.

### 9.4 Schema and migrations

- **One schema.** All core tables live in `database.schema` (default `retrieve`). A
  name starting with `pg_` is refused, in the configuration and in `--schema`:
  PostgreSQL reserves that prefix for system schemas, so `CREATE SCHEMA` fails. (Up to
  v0.2.0 the default was `pg_retrieve`, which therefore never worked; found 2026-12-18.)
  Migration files never name it: the runner sets `search_path` to the schema, then
  `public`, where extensions usually live. Packages migrate only their own schemas (8.2).
- **Files.** Numbered plain SQL files shipped in the package,
  `pg_retrieve/migrations/NNNN_<name>.sql`, applied in order, each in its own
  transaction. They need no superuser rights.
- **Before the first release** there is no data to keep: `0001_core.sql` is the whole
  schema and is edited in place, and a database built from an older edit is dropped and
  recreated (`DROP SCHEMA <schema> CASCADE`, then `migrate`). From the first release on,
  an applied file is never edited; a change is a new file.
- **Bookkeeping.** `schema_migrations(version, name, checksum, applied_at)` in the schema.
  A recorded file whose SHA-256 differs from the shipped one is an error, not a re-run.
  A database with a version newer than the code knows is refused, so an old image never
  runs against a newer schema.
- **Concurrency.** The runner holds a session-level advisory lock derived from the schema
  name for the whole run, and reads the bookkeeping only after taking it, so several
  replicas starting at once apply each file once.
- **Extensions.** `vector` and `btree_gin` are prerequisites. The runner runs
  `CREATE EXTENSION IF NOT EXISTS` for each before the files; if that is refused for lack
  of rights, it stops and names the statement a database administrator must run. It
  never changes extensions that are already installed.
- **When.** `pg-retrieve migrate` applies pending files and exits; `--check` only reports
  them. The service at start-up follows `database.migrate`: `auto` (default, for local
  development) applies them, `check` refuses to start while any is pending. `/ready`
  fails while the schema is behind the code (14.7).
- **Not migrations.** The per-index vector tables `chunk_vectors_<index_id>` and their
  HNSW indexes are created and dropped by the service, with the index or by a rebuild
  (3.5, 9.2).
- **Derived filter values.** The profile's declared fields (7.3) are stored per document
  as `fields jsonb`, with a GIN index, next to the raw `metadata`. Filters read `fields`
  only; a profile change rewrites `fields`, never `metadata`.
- **Tests** run against a disposable PostgreSQL 17 with pgvector, named by an explicit
  `PGR_TEST_DSN` that sets every connection parameter, so the libpq variables of a
  developer's shell can never point a test at a real database.

## 10. Ingest

### 10.1 Purpose

Ways to get documents in: write a whole document and let the server chunk and embed it
(10.2), or post pre-chunked, pre-embedded batches from a GPU host (1.6). Both need `write`
on the collection (`admin` for rebuilding the index). Both are API calls; no
client holds database credentials.

### 10.2 Writing a document

`PUT /collections/{c}/documents/{doc_id}` with a JSON body:

```
{
  "text": "---\ntitle: ...\n---\n# ...",        // required, Markdown with frontmatter
  "metadata": {"card": {...}},                   // optional, merged over frontmatter (9.2)
  "aliases": ["doi:10.1016/...", "inspire:123"], // optional, added to the derived ones
  "pages":   [{"page": 1, "start": 0}, ...],     // optional (9.2)
  "source":  {"pdf": "...", "git": "..."},       // optional
  "if_version": "<sha256>",                      // optional: replace only this version
  "fill": "server"                               // "server" (default) or "none"
}
```

- `doc_id` is the stable id of the document (3.4); it is the path segment and must match
  `[A-Za-z0-9._:-]+`. Ids are never derived from the content.
- The server normalises line endings, drops a leading byte order mark, parses the frontmatter, computes `version`,
  derives metadata, profile fields and aliases (7), and stores the document in one
  transaction together with the `after_store` hooks (8.3), the change-feed row and the
  audit row.
- If `version` and `metadata_hash` equal the stored ones and the index already holds
  that version, the call changes nothing and returns `"changed": false`.
- If only `metadata_hash` differs (a citation count, a licence, a journal reference), the
  server updates the stored metadata, filter values and aliases, writes the change-feed
  row, and does no chunking or embedding: metadata belongs to the document, not to its
  chunks. Chunks copy two things from it, which the same transaction brings up to date
  for the current version (decided 2026-12-26): their page range, when `pages` changes,
  and the title in their lexical data (12.8). Chunk ids and vectors stay. A title that is
  part of the embedding input (12.8) therefore keeps its old wording in the vectors until
  the text changes or the vectors are rebuilt.
- `if_version` makes the write conditional. A different current `version` returns 409
  with the current `version` in the body, so nobody overwrites a document they did not
  read. Omitted, the write is unconditional, as bulk ingest is.
- `fill: "server"` chunks the document and builds its lexical data, in the same
  transaction as the write. When the call returns, the document is `lexical` (`ready` in
  a lexical-only index), and the embedding queue (10.3) embeds the chunks when the server
  can call the index's model. Otherwise the document stays `lexical` until a worker posts
  the vectors (10.4). `fill: "none"` stores the document only, `pending`; a worker then
  posts chunks (10.4). The response returns `version`, `changed`, any warnings, and the
  `state` (10.3).
- **Chunker version.** The server chunks only with the chunker version the index records
  (3.2). After an upgrade that changed the chunker, a write that needs chunking is refused
  with 409 `chunker_mismatch` and stores nothing, until an empty `index:rebuild` (3.5)
  brings the index up to date. Reads, metadata-only writes and `fill: "none"` still work.
  Chunks cut by one version are never recorded under another (decided 2026-12-26).
- Conflicts of given aliases (7.4) and profile errors (a declared field of the wrong type) reject the
  whole write with 422 and a list of problems. Undeclared metadata is kept.
- A document over `ingest.max_chars` (default 20 million characters) is rejected with 413.

`DELETE /collections/{c}/documents/{doc_id}` removes the document, its chunks, vectors,
lexical data and aliases, and writes a change-feed row. An `If-Match` header with a
`version` makes it conditional. `POST /collections/{c}/documents:delete` takes a list of
ids, for pruning (10.5).

**Details (decided 2026-11-29, when implementing writes):**

- **Frontmatter** is a YAML mapping between a first line `---` and the next line `---`
  (or `...`). YAML dates and timestamps become ISO 8601 strings, so the stored JSON is
  plain. A header that is not a mapping counts as unparsable (9.2), as does one with a
  value YAML cannot build, such as the date `1995-00-00`. A single value that JSON or the
  database cannot hold (`.nan`, `!!binary`, `!!set`, a string with a NUL character) is left
  out, and a warning names it. Neither stops the write. Aliases (`*name`) and merge keys
  (`<<`) work, but may repeat at most 100,000 values and characters in all, counted before
  anything is copied: a few nested aliases can stand for billions of values. Above that, or
  when an alias refers to itself, the header counts as unparsable.
- **Title**: `metadata.title` when it is a non-empty string, else the first level-1
  ATX heading (`# ...`) after the frontmatter, else the `doc_id`.
- **Origin.** The body may carry `"origin": "ingest"` (default `"api"`); ingestion
  clients send it, so `outline` can tell an ingested paper from a note written through
  the API (4.6).
- **Profile.** Fields and aliases are derived with the collection's profile (7.2); a
  collection without one uses the built-in `generic`.
- **Field types** accept the obvious spellings and reject the rest as a profile error:
  `keyword` a string, number or boolean (stored as a string); `keyword[]` and
  `person[]` a list of those, or a single one as a list of one; `int` an integer of
  at most 64 bits or a string of its digits; `date` a date or an ISO 8601 string, stored as `YYYY-MM-DD`; `text` a
  string. A field absent from the metadata is absent from `fields`, not an error.
- **Aliases from the payload** are `scheme:value` strings. A scheme the profile declares
  gets that scheme's normalisation; any other is stored as given (trimmed). A value that
  another document of the collection holds is an alias conflict and rejects the write; for
  an alias derived from the metadata it is only a warning (7.4).
- **Pages** must have ascending `start` offsets within the text, pages from 1 or `null`
  (9.2), known pages strictly ascending, and no `null` entry directly after another;
  anything else is a 422.
- **Conditional writes.** `if_version` on `PUT` and `If-Match` on `DELETE` both answer a
  mismatch with 409 and the current `version`; a `DELETE` of a missing document is 404.
- **Order of locks.** The collection's row, then the document's, then the index's, then
  the document's index state. Writes and deletions of documents hold the first shared; a
  profile change (7.2) and the deletion of the collection hold it exclusively.
- **Deleting a collection** waits for the work in progress on it, by that order; a write
  that comes later gets 404. The vector table is dropped last, as that locks `chunks` and
  so every search of the service until the commit (3.5). This deletion,
  `documents:delete` and a rebuild (3.5) may remove more chunks than fit into
  `database.statement_timeout_ms`, so their statements may take 30 minutes instead.
- **Pruning.** `documents:delete` takes `{"doc_ids": [...], "force": false}` and applies the
  guard of 10.5: more than `ingest.prune_max_fraction` of the collection is refused (409)
  without `force`. Ids that do not exist are reported, not an error.
- **Listing for synchronisation.** `GET /collections/{c}/documents?fields=hash` returns
  `doc_id`, `version` and `metadata_hash` per document in `doc_id` order, paged with
  `limit` (default 1,000, at most 10,000) and an opaque `cursor`.

### 10.3 Index states and visibility

Per document, `state` is one of:

| State | Meaning |
|---|---|
| `pending` | the version is stored; its chunks or their lexical data are not all there yet |
| `lexical` | chunks and lexical data exist, vectors are still arriving |
| `ready` | chunks, lexical data and all vectors exist (a lexical-only index skips `lexical`) |
| `failed` | the server's work failed after retries; `error` says why |

- A new document is searchable lexically as soon as it is `lexical`; the vector leg
  skips it until `ready`.
- A new version of an existing document leaves the previous version serving until the new
  one is `ready`; the switch is one transaction and the old chunks go to `chunk_history`.
  A re-ingest therefore never shows a half-filled document. In a lexical-only index,
  `lexical` is `ready`. The exact rules are in 9.3.

**The embedding queue.** The service keeps no local state and may run as several
replicas, so its background work is a queue in the database: the rows of
`document_index_state` with `queued` true. A row is queued when the server has work to
do for the current version: chunking it or rebuilding the lexical data of its chunks
(after a rebuild, 3.5), embedding its chunks (a write or a rebuild with `fill: "server"`,
or a chunk batch without vectors), or several of these. The server "can call" an index's model when the configuration has an embedding
model of that name with an `endpoint` and the fingerprint stored in the index
(14.3). Chunking needs no model, so a row is always queued for it; a row is queued for
embedding only when the server can call the model, and otherwise leaves the queue once
it is `lexical`, to wait for a worker's vectors.

- Every replica runs `ingest.embed_concurrency` workers. A worker claims one row with
  `SELECT ... WHERE queued AND (lease_until IS NULL OR lease_until < now())
  ORDER BY updated_at FOR UPDATE SKIP LOCKED LIMIT 1`, sets `lease_until` to now plus
  `ingest.lease_s` (default 600) and commits, so a crashed replica's claims run out and
  another replica takes them over.
- With the claim it chunks the current version if its chunks are missing, builds lexical
  data where a rebuild removed it (to `lexical`), embeds the chunks without a vector in batches of at most the model's `batch_size`,
  taking vectors from the cache where it can, and finishes with `ready`, the switch of
  9.3 and `queued` false. Each step commits on its own, so a taken-over claim resumes
  where the last one stopped. A row whose current version, or whose index
  settings, changed since the claim is left to the next claim.
- A refused call (HTTP 429) is no failure of the document: the row goes back to the queue
  with its `attempts` unchanged, and the queue stops calling that model for a while
  (14.3, "Pause after a refusal"). Until then workers claim, of the indexes that use the
  model, only `pending` rows, whose chunks and lexical data need no model.
- Any other failure (a model error, a timeout) increments `attempts` and sets
  `lease_until` to a retry delay that doubles from `ingest.retry_base_s` (default 30).
  After `ingest.max_attempts` (default 5) the row becomes `failed` with the last
  `error`, and `queued` false. Model output the server cannot use, such as a vector of
  the wrong dimension, fails at once. A failure counts only for the document version and
  index settings the work began with: when either has changed since, it is dropped.
- The queue holds no other work and runs no schedule of its own.
- Its model calls give way to searches (14.3, "Searches before indexing").
- Replacing a document replaces all of its chunks, because chunk ids and
  boundaries follow from the text. After the switch the old chunks and vectors are
  deleted; only `chunk_history` rows remain. A single document can therefore be replaced
  at any time without touching the rest of the collection.
- **Reuse of vectors (proposed).** The server keeps an embedding cache keyed on the
  embedding fingerprint and the SHA-256 of the chunk text (`embed.cache`, default on).
  A chunk whose text is unchanged in a new version takes its vector from the cache and
  skips the model call. Most revisions of a paper change few chunks, but shifted chunk
  boundaries limit the saving; measure it before relying on it.
- `failed` documents are retried by re-posting the document with `fill: "server"`, which
  clears the failure (`attempts`, `error`) even when nothing changed, or for the whole
  collection by `POST /collections/{c}/index:retry` (`write`), which queues every `failed`
  row again with `attempts` reset. There is no automatic sweep: an endpoint that stays
  down would otherwise be called forever. `GET /collections/{c}/index` reports
  counts per state, the queue length, and the number of chunks the endpoint truncated
  (12.8).

### 10.4 Chunk batches from a worker

As in 1.6: a worker that holds the document text chunks it with the shared chunker and
posts to `POST /collections/{c}/index/chunks` the document id, `version`,
chunker version, embedding fingerprint and the chunks, with or without vectors. The
document must exist with that `version`, or the batch is rejected (409). It needs `write`
on the collection. Body:

```
{
  "doc_id": "delphi-note-91-123",
  "version": "<sha256>",
  "chunker_version": "markdown/1/3f2a9c1e",
  "embed_fingerprint": "9d1c...",          // null for a lexical-only index
  "n_chunks": 42,
  "chunks": [{"seq": 0, "char_start": 0, "char_end": 3412, "part": "text",
              "heading_path": ["Introduction"], "text": "...",
              "vector": [0.012, ...],      // optional
              "truncated": false}]         // optional: the vector is of a cut input (12.8)
}
```

Rules:

- A batch whose fingerprint or chunker version differs from the index's is rejected (1.6).
- The server recomputes `chunk_id`, line numbers and page ranges from `seq` and the
  character offsets, so clients cannot assign ids. Clients send `seq`, `char_start`,
  `char_end`, `part`, `heading_path`, `text` and optionally the vector. Offsets must lie
  within the document and `seq` below `n_chunks` (422).
- The server does not check `text` against the stored document: the removals of 12.7
  mean a chunk's text is not a plain slice of it, and checking would mean re-running
  the chunker. Posted text is trusted on the strength of `write`, like a written
  document.
- Chunks of one document and version may arrive in several batches, in any order. Every
  batch states `n_chunks`, and a batch whose count differs from an earlier one is
  rejected (409). The document is `lexical` once all chunks are present and `ready` when
  every vector is.
- Posting the same `seq` again is idempotent: a chunk equal to the stored one in offsets,
  `part`, `heading_path` and `text` is accepted, and its vector is stored if the chunk
  has none yet; a stored vector is kept. A chunk that differs is rejected (409). This
  lets a worker post vectors for chunks the server cut itself (10.2) and resend a batch
  after a timeout.
- Vectors must have the index's dimension; a vector for a lexical-only index is rejected
  (422). A batch with chunks that lack vectors is accepted only when the server can call
  the index's model (10.3), which then embeds them through the queue; otherwise it is
  rejected (422), because nothing would ever complete them.

**In a batch system (2026-12-24).** `deploy/slurm-worker` runs the worker below as one
SLURM job in Singularity containers: it starts the model server, checks its vectors, and
rebuilds and fills the named collections in turn, then exits. The job starts each rebuild
itself (`fill: "none"`, 3.5), so waiting in the queue does not degrade search; its token
therefore needs `admin` on those collections.

**The worker command (decided 2026-12-05, when building the GPU worker).** `pg-retrieve
fill <collection>` is the embedding worker of 1.6: an API client that fills a
collection's index with vectors made by a model server next to it, usually vLLM on a GPU host (14.3).

- **Text from the service.** The worker reads each document's stored text with
  `GET /collections/{c}/documents/{doc_id}`, not from files. One command thus serves a
  bulk load (run `pg-retrieve ingest` or a deployment package's chain first, which
  stores the documents and indexes them lexically) and a re-embedding (a rebuild with
  `fill: "none"`, 3.5, over documents already stored), and it chunks exactly the text, title
  and `version` the server holds. The cost is one read per document, about 230 MB for
  DELPHI.
- **What to fill.** `GET /collections/{c}/index/documents?state=pending,lexical`
  (`read`) lists the documents in a given state, in `doc_id` order and
  paged like the document list (10.2), each with `doc_id`, the current `version`,
  `state`, `queued` and `n_chunks`. The worker fills every `pending` and `lexical`
  document. `failed` ones are left to `:retry` (10.3); a row the server
  is working on (`queued`) is filled too, which is harmless because posted vectors and
  the queue's vectors go to chunks without one and a stored vector is kept (10.4).
- **The model entry from the index.** `GET /collections/{c}/index` returns
  under `embedding.entry` the model entry the index stored (3.3), without `backend` and
  `endpoint`, which are the service's own. The worker takes the prefixes,
  `normalise`, `dimension` and `batch_size` from it, recomputes the fingerprint and
  stops if it differs from the index's. It has no model configuration of its own: only
  the server's URL (`--embed-url` or `PG_RETRIEVE_EMBED_URL`), an optional key
  (`PG_RETRIEVE_EMBED_KEY`), and the name the server knows the model by
  (`--embed-model`, default the entry's `model`). A lexical-only index is refused (2):
  there is nothing to embed.
- **Checks before work.** The worker stops before sending anything (exit 2) when the
  `chunker_version` its own chunker computes from the index's options differs from the
  index's (the client package differs from the service's: install the service's
  version), and (exit 1) when the model server does not list the model, cannot be
  reached or returns vectors of another dimension, and when the compatibility check of
  14.3 fails, which it runs first when the service can call the model.
- **Per document.** Chunk with the shared chunker, embed the chunks with the context
  line of 12.8 in batches of the entry's `batch_size`, normalise when `normalise` is
  true (the same client code as the service, 14.3), and post them with their vectors in
  batches of at most `--batch` chunks (default 256, 1.6), all stating `n_chunks`. A
  `version_mismatch` (409) means the document changed meanwhile; it is reported and
  left to the next run. Documents go `--jobs` at a time (default 4); model requests in
  flight are at most `--concurrency` (default 8).
- **Options.** `--limit N` fills at most N documents, for a trial run on a new GPU;
  `--dry-run` only lists what would be filled. URL and token as for `ingest` (10.7).
- **Output and exit.** One line per filled or failed document on stderr, a summary on
  stdout. Exit 0 when all succeeded, 1 when any document failed, 2 for usage, settings
  or the checks above. Nothing is retried within a run; the next run picks up what is
  still `pending` or `lexical`.
- **Not built yet:** the `semantic` chunker's `embed` callback (12.5.3).

### 10.5 Synchronising a collection

- `POST /collections/{c}/diff` takes a manifest, a list of `{doc_id, version,
  metadata_hash}`, and returns `to_upload` (missing or different), and `to_delete`
  (present in the collection, absent from the manifest). It deletes nothing. The client
  uploads the first list, and prunes the second only when it chooses to, with
  `documents:delete`. A `dry_run` of a prune is the `diff` call itself.
- Idempotence: a document whose `version`, `metadata_hash` and index state already match
  is skipped. A client may therefore run the whole chain again at any time. "Index state
  matches" means that the document is not `failed`: a failed
  document is listed in `to_upload` even when its hashes match, so the next run retries
  it (10.3). A document that is `pending` or `lexical` while it waits for a worker's
  vectors is not listed, since sending it again would not help (decided 2026-12-05).
- Deletions need `write`. Because a wrong manifest can empty a collection, `diff` returns
  `to_delete` only when `allow_prune` is true in the request, and a prune of more than
  `ingest.prune_max_fraction` (default 0.2) of the collection is refused without
  `force: true`.

### 10.6 Hooks and the change feed

- The hooks of 8.3 run in the same transaction as the write: `validate` before it,
  `after_store` and `after_delete` after.
- Every put and delete adds a row to `document_changes`, and so does an alias handed to
  another document (7.4). `GET /changes?collection=...
  &after=<seq>&limit=` returns the rows of readable collections in order, with the cursor
  for the next call; it is the way for a package running as a separate client to learn
  what changed (8.8 item 4). Rows are kept for `changes.retention_days` (default 30); a
  cursor older than that gets 410 and the client lists the collection with `diff`.
- **No change is skipped** (decided 2026-12-30). `seq` is given at the insert, but a row is
  visible from the commit, so a higher number can appear before a lower one. A write
  therefore takes a shared advisory lock on the last `seq` given out before it adds its
  first row. The feed reads that number, then the lowest one locked, and returns nothing
  above either: a write in progress holds back what follows it, also in other
  collections, until it ends. Nothing waits for a lock. Ordering the writes themselves
  was rejected, since one cursor covers all collections and a lock for all of them would
  put ingestion in a queue.

### 10.7 The generic ingest CLI

`pg-retrieve ingest <directory>` is an API client for anyone with a folder of Markdown:
it walks the directory the user names, uses the relative path without extension as
`doc_id`, sends the files with `fill: server`, and with `--prune` runs the diff and
prunes. It reads no sidecars and knows no corpus. Corpus-specific chains (8.6) use the
same client library, `pg_retrieve.client`, and the same endpoints.

**Details (decided 2026-12-05, when implementing the CLI):**

- **Command.** `pg-retrieve ingest <collection> <directory> [--prune] [--force]
  [--dry-run] [--jobs N] [--url URL]`. The service URL comes from `--url` or
  `PG_RETRIEVE_URL`, the token from `PG_RETRIEVE_TOKEN` only, as for `pg-retrieve mcp`.
- **Files.** Every `*.md` file below the directory, in sorted order. Files and
  directories whose names start with `.` are skipped, and symbolic links to directories
  are not followed. A file must be UTF-8.
- **`doc_id`.** The relative path without the `.md` extension, with `/` replaced by `.`:
  `notes/1991/n-123.md` becomes `notes.1991.n-123`. A path with a character outside
  `[A-Za-z0-9._:-]` fails that file. Two files that map to the same id (`a/b.md` and
  `a.b.md`) stop the run before anything is sent.
- **Manifest first.** The CLI reads every file, removes page markers, and computes
  `version` (`content_hash`) and `metadata_hash` (`payload_hash` with only `pages`) on
  the client. It sends the manifest to `diff` and puts only `to_upload`, each with
  `fill: "server"` and `origin: "ingest"`, `--jobs` at a time (default 4). Nothing is
  retried within a run; the next run repairs what failed.
- **Pruning.** With `--prune`, the diff is asked for `to_delete`, which is deleted with
  `documents:delete` after the uploads. The prune is skipped, and the run fails, when any
  file could not be read or uploaded, and when the server reports that the prune needs
  `force` and `--force` was not given. `--dry-run` sends only the diff and prints what
  would be uploaded and deleted.
- **Output and exit.** One line per uploaded, deleted or failed document on stderr, a
  summary on stdout. Exit 0 when everything succeeded, 1 when any file failed or a prune
  was refused, 2 for a usage or settings error.
- **Client library.** `pg_retrieve.client.Client(url, token)` wraps the endpoints the
  CLI uses (`diff`, `put_document`, `delete_documents`) and raises `ClientError` with
  the status and the server's error body. `pages_from_markers(text, first_page=1)`
  returns the text without marker lines and the `pages` map (`None` without markers),
  and raises `MarkerError` with a line number. The CLI takes `first_page` from the
  frontmatter key `source.first_page`.

**Page markers (decided 2026-11-29).** The server never parses page markers; it takes the
`pages` map of 9.2. The client library provides `pg_retrieve.client.pages_from_markers(text)`,
which turns markers in Markdown into that map, and the generic CLI applies it to every
file. The convention, so that exporters have something to aim for:

- A marker is a whole line, an HTML comment: `<!-- page: 12 -->`, which starts PDF page 12
  and is valid for all text up to the next marker. The numbered form is preferred because
  it survives excerpts and pages without text.
- The unnumbered form `<!-- page-break -->` is what a plain Docling export with
  `page_break_placeholder` produces. It separates two pages and is counted from
  `first_page` (default 1, from the frontmatter key `source.first_page` when present).
  Text before the first numbered marker is page `first_page`.
- Page numbers are PDF page indexes counted from 1, not printed page labels. Mixed forms
  in one file, a number that goes backwards, or an unparsable marker fail the file with
  its line number; nothing is guessed.
- The client removes the marker lines from the text before sending it. With a marker line
  that has a blank line on both sides, one of the two blank lines goes too, so paragraph
  structure is unchanged. `pages[].start` offsets refer to the text as sent and stored, so
  chunks, vectors and the lexical index never see a marker.
- Files without markers send no `pages`; their pages are `null`.

A consequence to know: line numbers (4.6) count the stored text, so for a file with
markers they differ from the line numbers of the exported file. Citations by line made
against the old, marker-free DELPHI files stay valid, because those files are ingested
as they are.

Corpus-specific ways to produce `pages` (such as reading Docling JSON provenance) belong to
the deployment package, which posts `pages` directly (A.3).

### 10.8 Scheduled ingestion

The service has no scheduler and runs no ingestion of its own. Keeping a collection
current is the job of the package that owns the corpus (8.6), run on a schedule outside
the service. The core only makes repeated runs cheap and safe.

**Jobs.** A package exposes ingestion as commands that can be re-run at any time, each
doing one step: fetch metadata, detect new versions, convert, synchronise. A
synchronising run follows one pattern:

1. Build the manifest of the documents it holds (`doc_id`, `version`, `metadata_hash`).
2. Send it to `diff` (10.5) and upload only `to_upload`.
3. Prune only when the job is configured to, never after a partial fetch (below).

An unchanged document costs one manifest line. A metadata-only change is an update
without chunking or embedding (10.2). Only changed text is chunked and embedded (10.3).

**Schedules are deployment configuration.** The reference platform runs each job as a
Kubernetes CronJob with the package's container image and one command. Elsewhere the
same commands run from cron, a systemd timer or a CI schedule. The core spec fixes no
frequency. Each package documents the jobs it offers and a suggested schedule.

**Credentials.** A job authenticates with a pg-retrieve token holding `write` on its
collections (1); pruning also needs `write`, re-embedding `admin`. It never holds
database credentials. The token is a secret of the job, not of the service.

**State of a job.** The service keeps no local state, and a job should not need to
either. What a job needs between runs belongs in one of three places:

- the corpus source of truth, such as a registry or the documents themselves in a Git
  repository, so additions have history and review;
- a cache that can be rebuilt (fetched metadata, converted Markdown), on a persistent
  volume or object storage, or simply rebuilt each run;
- the collection itself, which `diff` compares against.

**Failures.** A job exits non-zero on any failure, so the scheduler reports it. It
writes the documents it could build and leaves the others as they are. A job that could
not fetch its whole source must not prune, because a short manifest would delete
documents that still exist; the prune guard (10.5) is the second line of defence. A
failed run is repaired by the next one, since every step is idempotent.

**Outbound requests.** Metadata lookups by an ingestion job (for example a literature
database queried by identifier) send identifiers only, never document content. Content
goes only to the configured model endpoint, and only from the service or a worker
posting chunks (10.4). A job observes the rate limits of the sources it queries.

**Concurrency.** Two runs of the same job must not overlap: the scheduler forbids it
(for a CronJob, `concurrencyPolicy: Forbid`). Different jobs writing the same document
are safe at the level of the API, as the last write wins, but should be avoided: one job
owns the text of a document, and metadata comes from the same job or through it.

### 10.9 Decisions taken

- A document is stored once; chunks, vectors and lexical data belong to the index
  (decided 2026-11-28).
- `version` is the SHA-256 of the stored text, so clients can compute it; `metadata_hash`
  is separate (decided 2026-11-28).
- Chunk ids are computed by the server (decided 2026-11-28).
- A new version replaces the old one in the index only when complete (decided 2026-11-28).
- Deletions are explicit and guarded; a manifest diff never deletes by itself (decided
  2026-11-28, resolving 8.8 item 10).
- Whole-document write with a version check is part of the core API (resolving 8.8 item 1).
- The change feed is a core endpoint (resolving 8.8 item 4).
- Page provenance reaches the core only as the `pages` map; markers are a client-side
  convention (10.7), never parsed by the server (decided 2026-11-29, resolving 8.8 item 7).
- The map may mark unknown stretches with `"page": null`, which widen page ranges instead
  of dropping the whole map (decided 2026-12-20, 9.2), since the Docling fallback finds
  98% of pages but leaves most long documents with one or more pages it cannot place.
- Decided 2026-12-02, before implementing indexes: a write with `fill: "server"` chunks
  and indexes lexically in its own transaction, only embedding is deferred; background
  work is a queue in `document_index_state` claimed with `SKIP LOCKED` and leases;
  `failed` rows are retried by hand, not by a sweep; every chunk batch states
  `n_chunks`; re-posted chunks are idempotent and may add vectors; chunks without
  vectors need a model the server can call.

## 11. HTTP API

### 11.1 Conventions

- JSON over HTTPS. `Authorization: Bearer <token>` on every call (1.2, 1.3). No anonymous
  access.
- A collection the caller cannot read is 404; an action above the caller's role on a
  readable collection is 403 (1.5). Other codes: 409 version mismatch, 410 gone
  (superseded chunk, expired cursor), 413 too large, 422 validation, 429 rate limit,
  502 a model endpoint failed where no fallback exists (14.3).
- Errors are `{"error": "<code>", "message": "...", "detail": {...}}`.
- **What cannot be stored** is 422 `invalid`, naming the field and the line: a NUL
  character, a lone surrogate, or a number that is infinite or not a number, anywhere in a
  body, the path or the query. PostgreSQL holds none of them, and nothing is dropped
  silently: the client corrects its data. The MCP tools answer the same way.
- Lists are paged with `limit` and an opaque `cursor`; the response has `next`.
- The same names and meanings as the MCP tools (4.4), so one description serves both.
- The OpenAPI document is served at `/v1/openapi.json` and is the reference for payloads.
- **Version in the path (decided 2026-12-23).** The HTTP API is served under `/v1`:
  `/v1/search`, `/v1/collections/...`. This specification writes endpoints without it.
  - It is the major version of the API, not of the software. It changes only when existing
    clients would break. New endpoints, optional request fields and response fields do
    not change it, so clients ignore response fields they do not know.
  - A `/v2` would be served beside `/v1` for a time, so that clients can move.
  - Until release 1.0, `v1` may still change in breaking ways, named in the changelog.
  - Not under `/v1`: the MCP endpoint, whose protocol negotiates its own version (4.2);
    `/health` and `/ready`.
- **Prefix of the deployment.** `server.path_prefix` (default empty) is put before `/v1`,
  so that several services can share one host name: with `/api`, search is
  `/api/v1/search`. The service serves the prefixed paths itself, so a router forwards
  them unchanged, and links and the OpenAPI document are right.
  `mcp.path` is a full path of its own and does not take the prefix. `/health` and
  `/ready` do not take it either: the platform probes the container directly. The
  configuration is refused when `mcp.path` falls on a probe or inside the HTTP API.
- **Client setting.** `PG_RETRIEVE_URL` is the service's address with the prefix and
  without the version (`https://search.example.org`, `https://example.org/api`); the
  client adds `/v1`. `pg-retrieve mcp` takes the host from it and `--path` as the full
  path of the MCP endpoint.

### 11.2 Endpoints

| Area | Endpoint | Role |
|---|---|---|
| Identity | `GET /me`, `GET/POST /me/tokens`, `DELETE /me/tokens/{id}` (1.7) | any |
| Collections | `GET /collections` (`detail=true`: as MCP `list_collections`, 4.9), `POST /collections`, `GET/PATCH/DELETE /collections/{c}` | read / service admin / admin |
| Grants | `GET/POST/DELETE /collections/{c}/grants` (1.7) | admin |
| | `GET/POST/DELETE /grants` (all grants, prefix patterns) | service admin |
| Profiles, lexicons | `/profiles`, `/lexicons`, `/collections/{c}/profiles` (2.6, 7.2) | read / admin |
| Index | `GET /collections/{c}/index` (3.3), `POST /collections/{c}/index:rebuild` (3.5) | read / admin |
| | `POST /collections/{c}/index:refresh-stats` (6.5) | write |
| Documents | `GET /collections/{c}/documents` (list, `fields=`, filters, cursor) | read |
| | `GET /collections/{c}/documents/{doc_id}` (`lines`, `section`, `pages`) | read |
| | `GET /collections/{c}/documents/{doc_id}/outline` | read |
| | `PUT`, `DELETE /collections/{c}/documents/{doc_id}` (10.2) | write |
| | `POST /collections/{c}/documents:delete`, `POST /collections/{c}/diff` (10.5) | write |
| Chunks | `POST /collections/{c}/index/chunks` (10.4), `POST /collections/{c}/index:retry` (10.3) | write |
| | `GET /collections/{c}/index/documents?state=` (10.4) | read |
| | `POST /collections/{c}/index:embed` (14.3, compatibility check) | write |
| | `POST /documents:list` (the body of the MCP `list_documents`, 4.9) | read |
| | `GET /chunks/{chunk_id}` (11.4) | read |
| Search | `POST /search` (11.3) | read |
| Packages | `POST /resolve`, `POST /visible`, `GET /changes` (11.5) | read |
| Service | `GET /info`, `GET /health`, `GET /ready` | `/info` any; probes none |

Documents are addressed by `doc_id` or alias (`scheme:value`) wherever 7.4 says so; a
`doc_id` that is also a valid alias form is read as an id first. Alias values may contain
`/` (DOIs), so the reading endpoints take the rest of the path as the reference
(`/collections/delphi/notes/documents/doi:10.1016/0370-2693(96)00001-x`); this stays
unambiguous because `documents` is a reserved segment (1.7).

### 11.3 Search

`POST /search`, body as the MCP `search` tool (4.4): `query`, `lex`, `vec`, `hyde`,
`collections`, `filters`, `mode`, `rerank`, `limit`, plus two parameters that
resolve 8.8 item 8:

| Parameter | Meaning |
|---|---|
| `fields` | profile or metadata field names to return with each hit (`rights`, `source`, `year`); only declared fields or `source` are accepted. Default none |
| `text` | `snippet` (default) or `full`: the whole chunk text in the hit; restricted documents give a caller without full text the limited snippet whatever this says (1.13) |

Each hit carries the fields of 4.6 and 4.4, the score components of 13.9 (`lex` with
its ranker, `vector`, `rrf`, `rerank`, `final`) and the requested `fields`; with restricted
text enabled also `rights` and `text_limited` (1.13). The response states the index settings used, whether
expansion and reranking ran, which legs ran, and the time each stage took. The same two
parameters are added to the MCP `search` and `get_chunk` tools. A request may switch each
stage (`mode`, `expand`, `expand_hits`, `rerank`, `lex_ranker`, 13.1) and tune fusion
(`leg_weights`, `protect`, 13.6), which is what the
evaluation uses (CLAUDE.md). The pipeline behind it is section 13.

### 11.4 Chunks and stale ids

`GET /chunks/{chunk_id}` returns text, provenance, neighbours and the requested `fields`.
An id that no longer exists but is in `chunk_history`
returns 410 `superseded` with the document id, the version it came from, the current
`version`, and the lines it covered; the caller can then read those lines of the current
document. The message differs when the versions are the same: then a rebuild with another
chunker replaced the chunk (3.5). An id that was never known is 404.

### 11.5 Endpoints for packages

For in-process and separate pg-retrieve-wiki and similar packages (8.5). All apply the
caller's access rights and reveal nothing about unreadable collections (resolving 8.8
items 2 and 3).

- `POST /resolve` takes a list of references (an id, an alias `scheme:value`, optionally
  with `#section`) and returns, per reference, the readable documents it matches. A
  reference matching only hidden documents looks like one matching nothing.
- `POST /visible` takes `doc_ids` (or collection and id pairs) and returns those the
  caller can read.
- `GET /changes` is the change feed of 10.6.

### 11.6 `/info`

Returns the service version, a hash of the effective configuration (14.6), the enabled packages
with versions, the models in use per stage (backend, model name, fingerprint, dimension),
the lexical backend, the index settings per readable collection (3.3), and the profile and
lexicon versions. It lets an evaluation run record exactly what it measured (CLAUDE.md).

The models and the lexical backend are those of the configuration, which new collections
get. What a collection really uses stands under `collections`, an object with an entry per
collection the caller can read, by name: `profile` (`name@version` or `null`) and `index`,
the settings as `GET /collections/{c}/index` returns them (3.3), among them the chunker
options, the model entry and the lexicon as `name@version`, without the counts, which cost
more and have their own route. Collections the caller cannot read are left out, not
mentioned (1.5).

### 11.7 Decisions taken

- The HTTP API mirrors the MCP tools for search and reading, so the two cannot drift
  (decided 2026-11-28).
- `/resolve`, `/visible` and `/changes` are the public contract that packages use instead
  of reading core tables (resolving 8.8 items 2 to 4).
- A stale chunk id is answered with 410 and the data to recover, not 404 (resolving 8.8
  item 9).
- `fields` and `text` on search resolve 8.8 item 8.
- `/v1` belongs to the service and is the same everywhere; the prefix before it belongs
  to the deployment (decided 2026-12-23, 11.1). Both come with the index change of
  section 3, so clients adapt once. The unversioned paths of v0.3.0 are dropped, not
  kept as aliases.

## 12. Chunker

### 12.1 Purpose and scope

The chunker cuts a stored document (9.2) into the chunks of its index. It decides what
the lexical and vector legs see and what a citation can point to, so its output must be
stable: the same text and options give the same chunks on the server and on a worker
(10.4). This section specifies the built-in `markdown` chunker. Written 2026-11-28;
everything here is proposed until the open points (12.10) are settled.

It works in two stages:

1. a **structure pass** (12.3), the same for every index: headings, sections, code,
   math, tables, paragraphs and sentences;
2. a **grouping strategy** (12.5), chosen per index: how those pieces are put together
   into chunks. `length` (the default) cuts near a target size, `section` cuts at
   headings, and `semantic` cuts where the meaning shifts.

Requirements it meets, from CLAUDE.md and sections 3 to 5:

- about 900 tokens per chunk with 15% overlap, breaking preferably at headings, code
  fences and paragraphs, never inside a code block (as qmd does, `docs/prior-art.md`);
- a heading path, character offsets, line range and page range on every chunk;
- the figure, table and equation treatment of 5.2;
- the heading tree of the outline (4.4) comes from the same structure pass, so sections
  and chunks agree;
- pluggable, so grouping strategies and other chunkers can be compared over
  the same documents (3.7, CLAUDE.md "Chunking").

### 12.2 Interface

```python
class Chunker(Protocol):
    name: str  # "markdown", or a third-party name
    version: str  # changes whenever the output can change

    def chunk(
        self, doc: Document, options: Mapping[str, Any], embed: Embedder | None
    ) -> list[Chunk]: ...


@dataclass(frozen=True)
class Chunk:
    seq: int  # 0, 1, 2 ... in document order
    char_start: int  # span in the stored text, end exclusive
    char_end: int
    part: Literal["text", "table"]
    heading_path: tuple[str, ...]  # heading titles from the top, at char_start
    text: str  # the text to index (12.7), not always the raw slice
```

- `Document` gives the stored `text`, `title` and the frontmatter's end offset.
- `embed` is passed only to a strategy that needs a model (`semantic`); the others get
  `None` and must not need it.
- The server derives `chunk_id` (9.2), line numbers and pages from `seq` and the offsets;
  a chunker never computes them.
- Offsets count Unicode code points of the stored text (Python string indices). Clients
  in other languages convert; UTF-16 or byte offsets are never stored.
- An index records `chunker`, `chunker_version` and the options (3.2), the strategy
  among them. Its `chunker_version` is `<name>/<version>/<first 8 hex of SHA-256 of the
  canonical JSON of the options>`, so changing the strategy or any option is a new
  chunker version and therefore needs a rebuild (3.5).
- Plugins register whole chunkers under the entry point `pg_retrieve.chunkers`, and
  grouping strategies for the `markdown` chunker under `pg_retrieve.chunk_strategies`.
  The chunker library is part of the client package, so a worker chunks with exactly the
  server's code; a batch with a different `chunker_version` is rejected (10.4).

### 12.3 Structure pass

A line-based scan of the text after the frontmatter. It is not a full CommonMark parser:
it recognises what Docling and hand-written Markdown produce, and treats everything else
as paragraph text. Blocks:

| Block | Recognised by | Atomic |
|---|---|---|
| heading | ATX `#` to `######` followed by a space; setext (`===`, `---` under at most 300 characters of text; more is a paragraph, usually a garbled scan) | yes |
| code | a fence of three or more backticks or tildes up to the matching fence, or to the end of the document | yes |
| display math | a line starting with `$$` up to the line ending with `$$` (often the same line); also `\[` ... `\]` | yes |
| table | consecutive lines starting with `\|` that include a delimiter row (`\|---`); an HTML `<table>` ... `</table>` | split by rows only (12.7) |
| image | a line that is only `![...](...)` | yes |
| horizontal rule | `---`, `***` or `___` alone on a line (not under text) | yes |
| list item | a line starting with `-`, `*`, `+` or `1.` and its indented continuation | no |
| paragraph | consecutive non-blank lines that are none of the above | no |
| blank | empty or whitespace-only lines | n/a |

- Headings inside code blocks are not headings.
- A heading's level is the number of `#` (setext: 1 for `=`, 2 for `-`). A leading number
  (`4.2`, `A.1`, `IV.`) is recorded separately as the section number for `get_document`
  selectors (4.4); the title keeps it.
- Docling sometimes emits every heading at level 2. The structure pass keeps the levels
  as written; inferring levels from section numbers is an option (`infer_levels`,
  default off) to evaluate.
- **Sections.** A section is a heading with the blocks up to the next heading of any
  level; text before the first heading is a section without a heading. Sections nest by
  level into the heading tree (title, number, level, char and line range), which is
  stored for the outline once per document version, independent of the index.
- **Sentences.** Paragraphs and list items are split into sentences at `.`, `?`, `!` or
  `:` followed by whitespace and a capital letter, a digit or an opening bracket, except
  after common abbreviations (`e.g.`, `i.e.`, `Fig.`, `Eq.`, `Ref.`, `et al.`, `cf.`,
  `vs.`, single capital initials), and never inside inline math. The list of
  abbreviations is an option (`abbreviations`). Sentences are the smallest units of the
  `semantic` strategy and the fine break points of the others.
- **Break points.** Between any two blocks, between sentences, at line ends and at
  spaces; never inside an atomic block, and never directly after a heading (a heading
  belongs to the text below it, so a break goes before it).

### 12.4 Sizes and options

Sizes are counted in characters, not tokens. The default target is 3,000 characters,
about 900 tokens at the 3.4 characters per token measured on the DELPHI corpus with both
candidate tokenizers (12.11); qmd itself cut at 2,700 characters. Characters keep the chunker independent of any tokenizer, so indexes with different
embedding models can share chunk boundaries (3.6) and a worker needs no model to chunk.
The cost is that the token count varies with the text: scanned and formula-heavy text
has fewer characters per token. 12.8 guards against exceeding a model's input limit.

| Option | Default | Used by | Meaning |
|---|---|---|---|
| `strategy` | `length` | all | `length`, `section` or `semantic` (12.5) |
| `target_chars` | 3000 | all | aim for chunks of this length |
| `max_chars` | 3600 | all | no chunk is longer (12.6) |
| `min_chars` | 500 | all | shorter pieces are merged with a neighbour (12.6) |
| `overlap` | 0.15 | all | share of `target_chars` repeated at the start of the next chunk, within a section |
| `window` | 0.3 | `length` | the break is searched in the last `window` share before the target |
| `scores`, `decay` | 12.5.1 | `length` | base scores of break points and their decay |
| `pack_level` | 2 | `section` | sections are not packed across a heading of this level or higher |
| `semantic_model` | the index's embedding model | `semantic` | fingerprint of the model that embeds sentences |
| `semantic_buffer` | 1 | `semantic` | sentences on each side embedded with a sentence |
| `semantic_percentile` | 90 | `semantic` | distances above this percentile of the document count as shifts |

### 12.5 Grouping strategies

All strategies return spans over the blocks and sentences of 12.3 and keep the common
rules of 12.6.

#### 12.5.1 `length` (default)

Cuts near the target size at the best structural break, as qmd does. The chunker walks
the document from the end of the frontmatter, cutting one chunk at a time.

1. **Rest fits.** If the remaining text is at most `max_chars`, it is the last chunk.
2. **Candidates.** Otherwise, every break point (12.3) between `start + target_chars ×
   (1 − window)` and `start + max_chars` is a candidate.
3. **Score.** Each candidate has a base score by what it separates:

   | Break before or at | Base |
   |---|---|
   | heading level 1 | 100 |
   | heading level 2 | 90 |
   | heading level 3 | 80 |
   | heading level 4 to 6 | 70 |
   | after a code, math or table block, or a horizontal rule | 60 |
   | blank line between paragraphs | 20 |
   | between list items | 10 |
   | sentence end | 5 |
   | line end | 2 |
   | space | 1 |

   The score is `base × (1 − 0.7 × (d / W)²)`, where `d` is the distance from the target
   end and `W` the window length; past the target the distance counts double. The
   highest score wins; ties go to the earlier position.

A chunk may span a section boundary when a section is short; its heading path is the one
at its start.

#### 12.5.2 `section`

Cuts at headings only, so a chunk is a section or a run of small sections, never half of
one with half of the next.

1. **Pack.** Walk the sections in order and add each to the current chunk while the
   total stays within `target_chars` and no heading of level `pack_level` or higher (a
   smaller number) lies between them. With the default, subsections of one chapter are
   packed together; chapters are not.
2. **Fits.** A section within `max_chars` that cannot be packed is a chunk of its own.
3. **Too long.** A section longer than `max_chars` is cut with `length` inside it, its
   pieces keeping its heading path, with overlap between the pieces.
4. **No overlap between sections.** Overlap applies only between pieces of one section.

The heading path of a packed chunk is that of its first section; the headings of the
others stay in its text, so they are indexed and visible.

#### 12.5.3 `semantic`

Cuts inside a section where the meaning shifts most, measured by embeddings of
consecutive sentences. Specified so that it fits the interface; built only when the
evaluation shows a need (12.9).

1. **Units.** The sentences of each section, with each atomic block and each table as a
   unit of its own.
2. **Embeddings.** Each unit is embedded together with `semantic_buffer` units on each
   side, by `semantic_model`, through `embed`. Units are embedded with the model's
   document prefix and without the context line of 12.8.
3. **Distances.** For each gap between consecutive units in a section, the distance is
   `1 − cos` of the two embeddings. A gap whose distance is above the
   `semantic_percentile` of all gaps in the document is a shift.
4. **Cut.** Each section is a span to start with; headings are always cuts. A span longer
   than `target_chars` that contains a shift is cut at its largest shift, and a span
   longer than `max_chars` at its largest distance, as long as both sides keep at least
   `min_chars`. Repeat until no span can be cut. Ties go to the earlier gap.
5. **Merge.** A span shorter than `min_chars` is merged with the neighbour in its section
   across the smaller distance, within `max_chars`.

Rules that follow from the model:

- `semantic_model` is a fingerprint (CLAUDE.md "Embedding compatibility") and part of
  the options, so it is part of `chunker_version`. A worker chunking for the index must
  use the same model and backend, or its batches are rejected.
- Embeddings are not bit-identical across hardware, so a near-tie can fall differently
  on another run. The chunks of one document version in one index are therefore
  computed once and never recomputed: an unchanged version is skipped on re-ingest
  (10.5), and chunk ids stay valid. A new version is chunked afresh, as with every
  strategy.
- Cost: one embedding per sentence, on the order of millions for the DELPHI corpus, on
  top of the chunk embeddings. A `semantic` index is filled by a worker with a GPU
  (10.4), not by the server through a shared gateway. Sentence vectors go through the
  embedding cache (10.3), keyed by the window text.

### 12.6 Rules common to all strategies

- **Coverage.** The chunks, in order, cover the text after the frontmatter: every block
  is in some chunk (removed parts of 12.7 aside), and consecutive chunks either touch or
  overlap.
- **Overlap.** The next chunk starts `overlap × target_chars` before the cut, moved
  forward to the next sentence or line start. There is no overlap when the cut is at a
  heading, so a new section starts clean, and the overlap never starts inside an atomic
  block (it then starts after the block).
- **Oversized atomic blocks.** A code or math block longer than `max_chars` is split at
  line ends, the only exception to "never inside a code block". Each piece is its own
  chunk; the opening line is repeated at the start of each piece's index text, or only
  its fence or math marker when the line is longer than 80 characters, and counts towards
  the piece's size. Headings directly before the block count towards its length. Short
  text before a block that no longer fits with it becomes a chunk of its own.
  Tables are split by rows (12.7).
- **Long sentences.** A sentence longer than `max_chars` (a garbled scan, a reference
  list without punctuation) is split at line ends, then at spaces.
- **Small pieces.** A last chunk, or a piece left by a cut, shorter than `min_chars` is
  merged into its neighbour in the same section if the result is within `max_chars`.
  This includes text next to a large table or an oversized code or math block: a
  shorter run of text directly before or after it, in the same section, joins the
  block's first or last piece, whose span then starts or ends with that text.
- **Heading path.** The heading path of a chunk is the path in force at `char_start`, or,
  when the chunk starts with a run of headings, at the last of them: a chunk that starts
  with `## 4 Results` and `### 4.1 Cross sections` is in 4.1. The outline maps each
  section to every chunk that overlaps it (4.4).

### 12.7 Figures, tables and equations

The defaults of 5.2, made precise:

- **Figures.** Image blocks and inline image links are removed from the index text. Alt
  text that is not a file name stays. Captions are ordinary paragraphs and stay.
- **Tables.** A table of at most `table_inline_max` characters (default 1,200) stays in the
  text flow as an atomic block. A larger table becomes its own chunks with `part:
  table`: the caption (the nearest paragraph within two blocks before or after the table
  that starts with `Table`, `Tab.` or `Tabelle` and a number), the header row and as many
  rows as fit `target_chars`, the header repeated in each piece. The index text leaves
  out column padding: runs of spaces become one space and runs of delimiter dashes
  `---`, and the sizes of pieces are counted after that. When caption and header together
  exceed `target_chars − min_chars`, the header is not repeated but split like the rows.
  The span of a table
  chunk covers its rows; the caption is copied into its text, so its offsets cover only
  the rows. For the surrounding text, the table is a cut with base score 60 in
  `length`, and the end of a unit in `semantic`.
- **Table quality.** A table whose cells are more than `table_max_empty` (default 0.5)
  empty, or whose non-empty cells are more than `table_max_garbled` (default 0.3) single
  characters or symbols, is marked broken and not indexed. It stays in the document and
  in reading; the outline lists it. The counts per document are reported by the index
  state, so the thresholds can be tuned on the corpus.
- **Equations.** Inline math stays in the sentence. Display math is an atomic block in
  the text flow. Both reach the lexical leg through the normaliser (2).

### 12.8 Text for the two legs

A chunk's `text` is what both legs index, built from the span with the removals of 12.7.
What each leg adds:

- **Lexical leg.** The normaliser (2) runs on `text`, and on the heading path and the
  document title, which are added to the chunk's `tsvector` (6.3) with weight A. The
  prose and symbol parts of 2.4 keep their own weights, which must not be A: symbols C,
  prose D. `ts_rank_cd` ranks a match in a heading higher; the BM25 ranker
  (6.4) ignores weights and counts those terms like body text. Whether headings help is
  for the evaluation; the option `index_headings` (default on) turns them off.
- **Vector leg.** The embedding input is the model's document prefix (from the
  fingerprint, CLAUDE.md "Task prompts"), then a context line
  `<title> | <heading path joined by " > ">`, then `text`. The context line is the
  option `context_header` (default on), so an evaluation can compare it. When the prefix
  holds the `{title}` placeholder (14.3), the title is filled in there and the context
  line is the heading path alone, left out for a chunk without headings.
- **Model limit.** When an index is created or rebuilt, the server checks that `max_chars` plus the
  length of the model's `document_prefix` (without a `{title}` placeholder), divided by `index.chars_per_token_min`
  (default 1.8, the 1st percentile measured in 12.11), plus 32 tokens for the context
  line when `context_header` is on or the prefix holds `{title}`, fits the embedding model's `max_input_tokens`, and
  refuses the index otherwise. The default 3,600 characters need 2,000 tokens plus the
  prefix and the context line, which fits EmbeddingGemma's 2,048 with a short prefix.
  This is an estimate for prose: a dense number table or a poor scan can need more than
  one token per character.
- **Inputs over the limit** (decided 2026-12-24, after 71 of 3,277 DELPHI documents
  failed because vLLM and the reference gateway refuse such an input with a 400). When
  the endpoint refuses a request as too long, the input is found by halving the batch,
  and cut at its end to 80% (and to at most two characters per token of the limit) until
  it is accepted. Only the embedding input is cut: the stored text, the lexical data and
  what is returned stay whole. The queue and the worker share the code, and the check of
  14.3 sends both servers the input as cut. Servers have no common code for this error,
  so it is recognised by the wording of vLLM, OpenAI, LiteLLM and llama-server; any other
  400 stays a permanent failure (10.3). A query that is too long is refused as before.
- **Counting.** Chunks embedded from a cut input are counted in the index state as
  warnings (`truncated_chunks`), once per stored vector, never silently. An endpoint that
  cuts by itself and reports only the total tokens of a request cannot show it per chunk;
  those are not counted, and the creation check is the guard.

### 12.9 Determinism, tests and what is built

- `length` and `section` are pure functions of the text, the title and the options: no
  locale, no randomness, no model, no clock. Regular expressions use explicit character
  classes so the result does not depend on the Python version.
- `semantic` is deterministic for given embeddings only (12.5.3); its chunks are computed
  once per document version and index.
- Any change of output for the same input bumps `version`. CI runs golden tests for
  `length` and `section`: fixture documents (headings at all levels, long code, display
  math, a large and a broken table, a paragraph longer than `max_chars`, frontmatter only,
  no headings, a non-English text, a chapter of many small subsections) with their
  expected spans and texts. A change of the golden files without a version bump fails.
  `semantic` is tested with a fake embedder that returns fixed vectors.
- The client library and the server import the same module, `pg_retrieve.chunking`;
  there is no second implementation.
- **Built first:** the structure pass, `length` and `section`. `semantic` is built when
  the evaluation shows that the other two fall short, for example on long chapters
  (CLAUDE.md "Chunking"). Published comparisons have found small and inconsistent gains
  for semantic chunking over structure-aware fixed-size chunking, at much higher cost
  (not re-checked for this spec).

### 12.10 Open points

1. **Characters or tokens.** Characters are proposed (12.4); the measurement (12.11)
   shows that both candidate tokenizers give nearly the same counts, so chunk boundaries
   can be shared between their indexes. The alternative, counting tokens with one fixed
   tokenizer, remains possible if the evaluation finds the varying token count harmful.
2. ~~**Own scanner or a parser library.**~~ Own scanner (12.12). The structure pass is specified as an own
   line scanner. markdown-it-py (with the dollar-math plugin) would cover more edge
   cases at the cost of a dependency, whose version would then be part of the chunker
   version.
3. **Table thresholds.** `table_inline_max` stays 1,200 characters for now. On the
   sample, 36% of tables are larger and hold 80% of the table text; 2,000 would give
   23% and 70%. The evaluation decides. The quality thresholds flag about 1% of tables
   each (12.11); whether those are the broken ones needs a look at examples.
4. **Sentence splitting** in non-English documents and in scans: the abbreviation list
   and the rule are tuned for English; check on the roughly 200 non-English documents.
5. **Agreement with qmd.** The base scores of `length` follow qmd's ordering (headings,
   then fences and rules, then paragraphs), but qmd's exact table and decay were not
   verified; the numbers here are ours.

### 12.11 Measured on the DELPHI corpus (2026-11-28)

A sample of 172 documents drawn from `md/manifest.jsonl` (40 each of notes, conference,
publications and theses, 6 each of other and reviews; seed 42; 20 MB), plus the
`content_vectors` table of the two qmd indexes (`docs/corpus.md`).

**Characters per token**, over 3,174 windows of 3,600 characters (the frontmatter
excluded), with the tokenizers of Qwen3-Embedding-0.6B and EmbeddingGemma-300m (the
latter from the public copy `unsloth/embeddinggemma-300m`, since Google's repository is
gated):

| Tokenizer | Whole documents | Window mean | 5th percentile | 1st percentile | Minimum |
|---|---|---|---|---|---|
| Qwen3 | 3.15 to 3.55 by category | 3.89 | 2.17 | 1.86 | 1.56 |
| Gemma | 3.28 to 3.73 by category | 3.87 | 2.23 | 1.77 | 1.48 |

- 3,600 characters were a median of about 1,000 tokens, 1,650 at the 95th percentile,
  2,000 at the 99th and 2,430 at most. EmbeddingGemma on the gateway accepts 2,048 tokens
  (`docs/cern-infrastructure.md`), so the earlier defaults (3,600 target, 4,800 maximum,
  2.5 characters per token) would have been truncated on dense text. Hence the new
  defaults: a 3,000 target and a 3,600 maximum, checked against 1.8 characters per token
  (2,000 tokens plus the context line).
- **qmd** cut by characters, not tokens: the distance between chunk starts never exceeds
  2,295 characters in either index, which is 0.85 of 2,700 (900 tokens at three
  characters, minus 15% overlap). The mean distance was 1,740 characters (gemma) and
  1,690 (qwen).

**Headings.** 175 level-1 headings (the title, one per document), then 2,380 at level 2,
2,444 at level 3, 1,696 at level 4 and 246 at level 5. Of 4,235 numbered headings, only 5
have a level that does not match the depth of their number. The heading heuristics of
the upstream repository already give consistent levels, so `infer_levels` is not needed
for DELPHI, and `pack_level` 2 packs subsections within a chapter as intended.

**Tables.** 1,817 pipe tables in the sample, median 822 characters, 90th percentile
4,600, largest 26,700. Larger than 1,200 characters: 36% of tables, 80% of the table text;
larger than 3,600: 13% and 55%. More than half the cells empty: 23 tables (1.3%); more
than 30% single-character cells: 22 (1.2%). A caption (`Table`, `Tab.`, `Tabelle` or
`Tableau` with a number) within six lines: 62%. These differ from the counts in 5.1,
which were measured on the whole corpus with other definitions; 5.1 is not changed.

**Other.** 95 code blocks, median 218 characters, 7 longer than 4,800 (author lists);
6,557 display-math lines; 155 of 172 documents in English, the rest French, German,
Italian and Spanish.

### 12.12 Settled when implementing (2026-11-29)

- **Own scanner** (open point 2): the structure pass is the line scanner of 12.3, with no
  parser dependency.
- **Built:** the structure pass, `length` and `section`. `semantic` is refused as an
  option until it is built; so is `infer_levels`.
- **Oversized code and math** leave the text flow like large tables: each piece is a
  chunk of its own, cut at line ends to about `target_chars`, with the opening line
  repeated in the index text of every piece after the first. Text around the block is
  chunked as if the block were a cut.
- **No break point at all** (a run longer than `max_chars` with neither spaces nor line
  ends, as garbled scans produce): a hard cut at `max_chars`, moved to the end of an
  atomic block if it would land inside one.
- **Table quality.** A single digit is data, not a garbled cell; single letters and
  symbols count as garbled. A broken table inside the text flow is removed from the
  index text, as a large one is.
- **Spans and gaps.** A table chunk's span covers its rows only; its header and caption
  are copied into its text, so consecutive chunks may leave gaps at headers, removed
  images and broken tables. Everything else is covered.
- **Headings before a block that leaves the flow (2026-11-30).** Headings directly before
  a large table or an oversized code or math block start that block's first piece: its
  span begins at the first heading and its text is the headings followed by the piece.
  The text before them is chunked as if the headings were a cut. So no chunk ends with,
  or consists only of, a heading (12.3). A broken table of any size stays in the text
  flow, where it is dropped from the index text, so the headings before it stay with
  the text after it.
- **`section` and headings without body (2026-11-30).** A section that holds only its
  heading (a title directly followed by `## Abstract`) is joined to the next section, so
  `section` never emits a chunk that is only a heading.
- **Option checks (2026-11-30).** Every option is checked when an index is created or rebuilt, with
  `ChunkerError` (a 4xx) on failure: sizes, `pack_level` (1 to 6) and `table_inline_max`
  (≥ 0) are integers and never booleans; `overlap` is in [0, 0.5), `window` in (0, 1],
  `decay`, `table_max_empty` and `table_max_garbled` in [0, 1]; `scores` is a mapping of
  the known break kinds to numbers ≥ 0; `abbreviations` is a list of non-empty strings;
  `index_headings` and `context_header` are booleans. Values are checked, never
  converted, so the version of options valid before the checks is unchanged.
- **Last piece of an oversized block (2026-11-30).** A last piece shorter than
  `min_chars` (typically just the closing fence) is joined to the previous piece when the
  two fit `max_chars`.
- **Long lines in tables and blocks (2026-11-30).** A row or line longer than the piece
  size (`target_chars` minus the header, at least `min_chars`) is cut further: after the
  last `</tr>`, else after the last space or tab, else at the limit. A one-line HTML
  table, common in Docling output, is therefore split like a pipe table.
- **A table with a header and no data rows** becomes one table chunk with its header.
- **Garbled cells** are those without a letter or digit, where letters are explicit
  ranges: ASCII, Latin-1 and Latin Extended (without `×` and `÷`), Greek, Cyrillic,
  superscript and subscript forms, and `µ`. So `μμ`, `γγ` or `χ²` are content, not
  symbols. A single character other than a digit still counts as garbled.
- **A fence inside a list item** ends the item; the fenced block, blank lines included,
  is a code block of its own, and continuation text after it is ordinary paragraphs.
- **Padding in tables (2026-12-24, chunker version 3).** Docling pads every column to its
  widest cell. Up to version 2 the padding was indexed and the header repeated with it:
  65% of the text of the DELPHI table chunks was padding, and 767 table and 58 text chunks
  were longer than `max_chars`, up to 16,011 characters. On 170 DELPHI documents, among
  them all with such chunks, version 3 gives 22% fewer chunks (table chunks 897 instead of
  2,799), none over `max_chars`, and every word of the old index text is still there.
- **Golden tests** run each fixture with both strategies at small sizes
  (`target_chars` 600, `max_chars` 800, `min_chars` 100, `table_inline_max` 300) and
  store the chunker version with the expected output, so a change of output without a
  version bump fails.

## 13. Search pipeline

### 13.1 Purpose and stages

How a `search` request (4.4, 11.3) becomes a ranked list of chunks. Written 2026-11-28;
everything here is proposed until the open points (13.11) are settled. The stages, each
switchable per request so the evaluation can compare them (CLAUDE.md):

1. **Scope** (13.2): the readable collections, each with its index, and the filters.
2. **Query plan** (13.3): the original query plus expanded or agent-supplied `lex` and
   `vec` queries.
3. **Legs** (13.4, 13.5): one ranked list per query and leg, over all collections.
4. **Fusion** (13.6): Reciprocal Rank Fusion of all lists.
5. **Hit expansion** (13.7): optional, by a package hook.
6. **Rerank** (13.8): optional, of the fused top candidates.
7. **Results** (13.9): limits per document, snippets, fields, score components.

| Switch | Values | Default |
|---|---|---|
| `mode` | `lex`, `vec`, `hybrid` | `hybrid` |
| `expand` | true, false | `search.expand.enabled` |
| `rerank` | true, false | `search.rerank.enabled` |
| `expand_hits` | true, false | false |
| `lex_ranker` | `ts_rank_cd`, `bm25` | `lexical.ranker` (6.2) |
| `leg_weights` | `{lex, vec}`, each > 0 and at most 10 | `search.rrf.leg_weights` (13.6) |
| `protect` | 0 to `limit_max` | `search.rrf.protect_k` (13.6) |
| `explain` | true, false | false: when true, every hit also reports its rank in each list |

### 13.2 Scope

- **Collections.** The request's `collections` (names or prefixes) intersected with the
  readable ones (1.5); none given means all readable. A named collection that is not
  readable behaves as nonexistent.
- **Current versions only.** Every leg reads chunks through `document_index_state`, so
  only the version currently served is searched (9.3), never the chunks of
  a version still being built or already replaced.
- **Filters.** The metadata filters (7.3) and `alias` filters (7.5) become one predicate
  on `documents`, applied inside each leg's statement before ranking, never after.

### 13.3 Query plan

The plan is the list of queries each leg runs. Every query carries a weight for fusion.

- **Agent queries.** When `lex` or `vec` is given, there is no expansion. `lex` queries go
  to the lexical leg, `vec` queries and `hyde` to the vector leg, each with weight 1. A
  `query` given as well goes to both legs as the original.
- **Human queries.** When only `query` is given, it always goes to both legs with weight
  `search.original_weight` (default 2, as in qmd). If expansion is on, the expansion
  backend adds up to `search.expand.max_lex` (default 2) lexical and
  `search.expand.max_vec` (default 2) vector queries, and a `hyde` passage when
  `search.expand.hyde` is on (default off, CLAUDE.md), each with weight 1.
- **Expansion backends.** `prompt` (a small chat model with instructions; the prompt text
  is configuration with a version, chosen per collection by the profile, 7.5) or `qmd`
  (the query-expansion model, served by the configured endpoint or a self-hosted
  vLLM, 14.3).
  Both return typed lines, `lex: ...`, `vec: ...`, `hyde: ...`, parsed the same way;
  unknown lines are ignored. Results are cached by backend, model, prompt version and
  query. A timeout (`search.expand.timeout_ms`, default 3000) or a parse failure falls
  back to the original query alone, and the response says `expansion: failed`.
- **Limits.** At most 4 `lex` and 4 `vec` queries; `query` and each `lex` and `vec` query
  at most 1,000 characters, `hyde` at most 4,000; more is a 422 error. `mode` decides
  which legs run: a request whose queries all go to a leg the mode switches off is a 422
  error (`nothing_to_search`).
- **Duplicates.** A query text that occurs twice for one leg (the original repeated as a
  `lex` query, say) runs once, with the larger weight.
- **Lexical syntax.** In a lexical query, text in double quotes is a phrase, and a term
  with a leading `-` is excluded. Phrases and exclusions restrict the candidates
  (`tsv @@`) without adding to the score (6.4); the remaining terms are ORed and scored.
  The normaliser of the index (2) runs on every term and phrase. A query of phrases
  alone, or whose other terms are all stopwords (`what is the "b quark"`), is scored by
  their words. A phrase whose tokens are partly prose and partly
  symbols cannot be matched by position, since the two are separate parts of the
  tsvector (2.4); it then requires all its tokens. An excluded phrase excludes the
  phrase, an excluded term any of its tokens. A query of stopwords only finds nothing.
- **Vector queries** are embedded with the model's query prefix (CLAUDE.md "Task
  prompts"), once, with the service's embedding model (3.1). A
  `hyde` passage is a hypothetical document, so it takes the document prefix, with
  `none` for a `{title}` placeholder (14.3). Query
  embeddings are cached by fingerprint, prefix and text.
- **Embedding failure.** Embedding the queries is a model stage (13.10). If it fails for
  a model, or the index has no embedding or its model is not available with the index's
  fingerprint, the vector lists of the indexes using that model are left out, and the
  response says so per collection. In `hybrid` mode the search goes on with the lists
  that remain; when no list at all can run, the request fails with 503
  (`model_unavailable`).

**Settled when implementing (2026-12-05).**

- Only the `prompt` backend is built. `qmd` reports expansion `unavailable` until the
  model is served and the prompt format it was trained on is checked; it is a backend
  of the same interface, not a change of the plan.
- The prompt text is the system message and the query alone the user message, so no
  query text is ever pasted into a template. Lines are parsed case-insensitively as
  `lex:`, `vec:` and `hyde:`; empty values, duplicates and lines beyond `max_lex` and
  `max_vec` (and a second `hyde`) are dropped, and `hyde` lines are dropped unless
  `search.expand.hyde` is on. An answer with no usable `lex` or `vec` line is a parse
  failure. The cache holds the model's raw answer, so changing a limit needs no new call.
- Expansion runs when it is on (request `expand`, default `search.expand.enabled`), the
  request has a `query` and no `lex` or `vec`, and the backend and its chat model exist
  (a model entry of 14.3). Otherwise it
  is `off` or `unavailable` as in 13.9. Its status is `ok` or `failed`; the response
  also carries `expansion_prompt` (`name`, `version`) when a prompt was used.
- Expanded queries obey the limits above: a query over 1,000 characters (a `hyde` over
  4,000) is dropped, not an error, since the client did not write it.
- Chat calls use the endpoint client of 14.3, shared with the embedding models, with
  the model entry's `max_tokens`, `temperature` and `extra_body`.

### 13.4 Lexical leg

One ranked list per lexical query, over all collections of the request (13.6).

- `tsvector` storage: the candidate set and score of 6.4 for `bm25`, or `ts_rank_cd` over
  the same candidates, in one statement with the collection, version and filter
  predicates. `pg_textsearch` storage: the extension's own operator and score, with the
  same predicates.
- **Query shape.** Without a filter, the matching chunks are first collected through the
  GIN index (6.3), in a materialised subquery with sequential scans disabled for the
  leg's transaction, and then joined with the served versions. As one plain join,
  PostgreSQL 17 expects one row and reads the tsvector of every chunk of the index
  instead. Measured 2026-12-24 on the DELPHI theses (38,903 chunks), warm cache:
  210 to 40 ms, 339 to 205 ms, 313 to 222 ms and, for a long query of common words, 601 to
  530 ms, where the ranking itself takes the time. With a filter the plain join stays: it
  starts from the documents the filter leaves and took 2 to 63 ms, against 31 to 162 ms.
- Each list holds the top `search.lex_k` chunks (default 50).
- The lexical score is reported with the name of the ranker that produced it. All
  collections of a request are ranked by the same ranker, with common statistics (6.4).
- While no index searched has BM25 statistics yet (6.5), a `bm25` request is ranked with
  `ts_rank_cd`, and the response says so.

### 13.5 Vector leg

One ranked list per vector query, over all collections of the request (13.6).

- The query vector is compared with `<=>` (cosine distance) on the index's vector table
  (9.2), and the score reported is the similarity `1 − distance`.
- **Approximate search.** The HNSW index with `hnsw.ef_search` = `search.vec.ef_search`
  (default 100). Because the version and any filter restrict the rows, the iterative scan
  is always on: `hnsw.iterative_scan = relaxed_order` with `hnsw.max_scan_tuples` =
  `search.vec.max_scan_tuples` (default 20,000). Relaxed order means the outer statement
  sorts the found rows again by exact distance.
- **Query shape.** The served-version and filter test is a scalar subquery with
  `LIMIT 1` on the vector table's rows, not a join: joined, PostgreSQL 17 flattens it
  and sorts every candidate by distance instead of walking the HNSW index. Measured
  2026-12-02 on 20,000 synthetic 64-dimensional vectors: 103 ms joined, 3 ms with the
  subquery and HNSW (recall@50 against exact 0.82 on random vectors, a worst case for
  HNSW; 1.00 with a 10% filter). A filter matching 0.25% of the chunks took 25 ms
  through HNSW and 2 ms exact, which is what the exact path below is for.
- **Exact search.** When a filter is selective, an exact scan over the filtered chunks is
  both faster and complete. If the filter matches at most `search.vec.exact_max`
  chunks (default 5,000, estimated from the documents matched times their chunk counts),
  the leg skips HNSW and orders the filtered chunks by exact distance.
- Each list holds the top `search.vec_k` chunks (default 50). A list that comes back
  shorter than asked because the scan limit was reached is marked in the response.

### 13.6 Fusion

**One list per query and leg (decided 2027-01-01).** Each leg asks every
collection for its top `lex_k` or `vec_k` chunks, in parallel, each in its own statement.
The answers to one query are then merged into one list, ordered by score (the similarity,
or the lexical score), ties by chunk id, and cut to `lex_k` or `vec_k`. The rank of a chunk
is its rank in this common list. This is the list one search over all chunks would
give, apart from the approximation of HNSW (13.5).

Until 0.7 every collection had its own list, and the best chunk of each got the same score
in the fusion, however badly it fitted.

- A collection that fits the query better fills more of the result, up to all of it. A
  client that wants hits of a certain collection searches it on its own.
- A chunk of a lexical-only collection, or of one whose vectors are missing or outdated
  (3.3), is in one of the two legs at most, and so ranks below a chunk found by both. The
  response says which collections these are.

Reciprocal Rank Fusion over the lists of 13.4 and 13.5:

```
rrf(c) = Σ over lists l containing c   W_leg(l) · w_l / (k + rank_l(c))
```

- `k` is `search.rrf.k` (default 60); `w_l` is the weight of the list's query (13.3);
  ranks start at 1.
- **Leg weights.** `W_leg(l)` is the weight of the list's leg, from the request parameter
  `leg_weights` `{lex, vec}` or `search.rrf.leg_weights` (default 1 and 1, which is plain
  RRF). It lets the evaluation sweep the balance of the legs per request, without a
  redeploy. A weight must be greater than 0 and at most 10, otherwise 422; a leg is
  switched off with `mode`, never with weight 0, so the response always says which legs
  ran. The response states the leg weights used. Origin: the weighted RRF of
  arXiv:2606.10381, which found dense 0.9, lexical 0.1 best on its corpus; that corpus
  had no normaliser and 2,500-character chunks, so it says nothing about the default
  here.
- Lexical scores and similarities are never compared with each other; the two legs, and
  different queries, fuse on ranks alone.
- With `mode` `lex` or `vec`, only that leg's lists are fused, so the result still
  carries an `rrf` score and is ordered the same way as a hybrid result.
- qmd adds a small bonus for top-ranked hits; here it is the option
  `search.rrf.top_bonus` (default 0, off) until the evaluation shows it helps. A chunk
  whose best rank in any list is 1 gets `top_bonus` added once; best rank 2 or 3 gets
  0.4 · `top_bonus` (qmd's ratio of 0.02 to 0.05).
- Ties are broken by the better best rank in any list, then by chunk id, so the same
  request on the same data gives the same order.
- The score components of a fused chunk are its best `lex` score over the lexical lists
  and its best `vector` score over the vector lists (absent when it is in none); with
  `explain`, its rank and score in every list, with the list's leg and query.
- **Cut.** The candidates for the next stages are taken from the fused order, skipping a
  chunk when its document already has `max_per_doc` candidates (13.9), until
  `max(search.fuse_k, limit)` are taken (default 30). Applying the per-document limit
  here, not after the cut, keeps a long document from crowding out the candidates of
  others before rerank sees them.
- **Protected original.** Expanded queries can drift from what was asked. With `protect`
  = p > 0 (request parameter, default `search.rrf.protect_k`, 0 = off), the lists of the
  original query alone are fused as above, and the top p chunks of that fusion (with the
  per-document limit) are protected: they come first in the candidate order, in their
  order there, and the cut fills the remaining places from the full fusion, skipping
  them. A protected chunk is therefore always a candidate, and without rerank keeps its
  place at the top of the result; rerank orders all candidates alike, protected or not,
  since it scores against the original query. Every chunk keeps its `rrf` score from the
  full fusion, and a protected one carries `protected: true`, so without rerank the
  order can differ from `rrf`. Protection applies only when expansion added queries
  (13.3) and is a no-op otherwise: agent queries have no original to protect when
  `query` is absent, and with `query` given the agent chose its queries itself. `p`
  larger than `max(search.fuse_k, limit)` is cut to it. Origin: the hybrid-protected
  retriever of arXiv:2606.10381, which keeps the top 5 of the original query and lets
  subquery results compete only for the rest.

**Settled when implementing (2026-12-05).** The request takes `leg_weights` as
`{"lex": w, "vec": w}`; a missing key takes the configured value. `protect` is an integer
from 0 to `search.limit_max`. The response states `leg_weights` and `protect` as used;
`protect` is 0 when protection did not apply. Protected candidates count towards the
per-document limit of the rest of the cut.

### 13.7 Hit expansion

When the request sets `expand_hits` and a package provides the hook (8.3), the fused
candidates are passed to `expand_hits(hits, reader)` after fusion. Added chunks carry
`rrf` 0, the component `expanded_from` (the hit that led to them) and enter reranking
like the others. Without reranking they follow the fused hits. This resolves 8.8 item 6:
a per-request switch and its own score component.

### 13.8 Rerank

Optional, with the backend from configuration (CLAUDE.md "No dedicated reranker"):

- **Input.** The rerank query is the original `query`; if there is none, the first `vec`
  query, else the first `lex` query. Each candidate is passed as its context line (title
  and heading path, 12.8) and its text, cut to `search.rerank.max_chars` (default 2,000)
  at a sentence end.
- **`llm` backend.** A small chat model is asked whether the passage answers the query,
  with a one-word answer (`max_tokens: 1`, `temperature: 0`). With `top_logprobs`
  (requested as 5), the score is `p(yes) / (p(yes) + p(no))`, where `p(yes)` is the sum
  of `exp(logprob)` over the returned tokens that equal `yes` after trimming whitespace
  and lowercasing (`yes`, `Yes`, ` yes`, `YES`), and `p(no)` likewise. A token absent
  from the top list counts as 0. If neither appears (a reasoning model emitting a
  control token first), the candidate cannot be parsed (see Failure). Without
  `top_logprobs`, the model is asked for a number from 0 to 10, parsed and divided by
  10. The prompt is configuration with a version. Reasoning must be off for this call;
  for models where it is on by default, the model entry's `extra_body` turns it off
  (14).
- **`cross-encoder` backend.** A cross-encoder such as Qwen3-Reranker, served by a
  self-hosted vLLM (14.3) and called on its rerank route: `POST {base_url}/rerank` with
  `{model, query, documents}`, one call for all candidates, the score being each
  result's `relevance_score`. The route is the Jina and Cohere shape that vLLM (and
  llama.cpp's server) offer, not part of the OpenAI API, so the endpoint must declare it
  (`routes: [rerank]`, 14.3). Optional: everything works without it (decided
  2026-12-05).
- **Calls** run in parallel up to `search.rerank.concurrency` (default 4). Scores are
  cached by backend, model, prompt version, query and chunk id.
- **Failure.** If any candidate is not scored within `search.rerank.timeout_ms` (default
  5,000) or cannot be parsed, the whole result keeps the fused order and the response
  says `rerank: failed` or `partial`, with the scores that did arrive reported. A
  partial rerank never reorders.
- **Blend.** The final score mixes the rerank score with the fused position, so the top
  retrieval hits keep influence, as in qmd:
  `final = (1 − β) · rerank + β · rrf / rrf_max`, with β 0.75 for fused ranks 1 to 3, 0.6
  for 4 to 10 and 0.4 below (option `search.rerank.position_weights`). With the option
  `search.rerank.blend` = `replace`, the rerank score alone orders. qmd's exact weights
  were not verified (`docs/prior-art.md`); these are ours.

**Settled when implementing (2026-12-05).**

- Only the `llm` backend with `top_logprobs` is built. A model whose answer carries no
  `top_logprobs` leaves that candidate unscored, so the rerank is `partial` or `failed`
  and keeps the fused order. The 0 to 10 fallback is an open point (13.11 item 6); the
  reference endpoint returns logprobs for every candidate model
  (`docs/cern-infrastructure.md`). `cross-encoder` is not built yet and reports
  rerank `unavailable`.
- The prompt text is the system message; the user message is `Query: <query>`, a blank
  line, `Passage:` and the candidate's context line and text. The call asks for
  `max_tokens: 1`, `temperature: 0`, `logprobs: true` and `top_logprobs: 5`, with the
  model entry's `extra_body`.
- The cut at `max_chars` goes back to the last sentence end (`.`, `!` or `?` before
  white space) or paragraph break in the second half of the allowance, else to the last
  white space, else it is hard.
- The candidate text is the stored Markdown of the chunk's span, as for results (13.9).
- Rerank orders all candidates of the cut (13.6), then `limit` are returned. The fused
  rank of the blend is the position in the candidate order (after protection), from 1;
  `rrf_max` is the largest `rrf` among the candidates. Ties keep the candidate order.
- The timeout covers the whole stage. Scores that arrived before it are reported; the
  order changes only when every candidate was scored.

### 13.9 Results

- **Per document.** At most `max_per_doc` hits from one document (request parameter,
  default 3), so one long thesis does not fill the list; the next document's hits move
  up. Hits from adjacent, overlapping chunks of one document both count. The limit is
  applied at the cut of 13.6.
- **Limit.** `limit` hits (default 10, at most 50), in final order.
- **Replaced chunks.** A candidate whose chunk was replaced or removed after the legs ran
  is dropped before rerank, and the next ones move up.
- **Snippet.** With `text: snippet`, up to `search.snippet_chars` (default 300) of the
  chunk, centred on the first occurrence of a lexical query term or phrase (compared
  case-insensitively on the raw text), or the chunk start when none occurs; cut at word
  boundaries, with the line range of the snippet. With `text: full`, the whole chunk text.
  Both are taken from the stored Markdown over the chunk's span (its raw text, as
  `get_document` returns it), not from the index text of 12.7, so the line range is
  exact. While an index still serves an older version than the stored document (9.3),
  only the index text of that version exists, and it is returned instead. The terms are
  those of the plan's lexical queries and the original query,
  without exclusions, and at least 3 characters long; phrases are tried before terms.
  For a restricted document and a caller without full text (1.13), the snippet is at
  most `access.restricted_text.snippet_chars` (default 200), chosen the same way, for
  either value of `text`.
- **Fields of a hit.** Those of 4.4 and 4.6, the requested `fields` (11.3), and the score
  components: `lex` (with `lex_ranker`), `vector`, `rrf`, `rerank`, `final`, `protected`
  when set (13.6), and with `explain` the rank in each list.
- **Response.** Besides the hits: for each collection the settings of its index, with the
  fingerprint (3.3); the queries that ran per leg, expanded ones included, so the evaluation
  sees what was searched; the status of expansion, hit expansion and rerank (`off`,
  `ok`, `partial`, `failed`); whether a vector list was cut short (13.5); the time each
  stage took; the time of the lexical statistics used by `bm25` (6.5); and the
  `trace_id` (15.2).
- **Stage status.** `off` (not asked for), `ok`, `partial`, `failed`, or `unavailable`
  when the request asks for a stage that has no backend configured or built; an
  unavailable stage is skipped, never an error. Without rerank, `final` equals `rrf`.

### 13.10 Limits and caches

- **Time.** The whole request is bounded by `search.timeout_ms` (default 15,000). Model
  stages have their own timeouts and fall back as above, so a slow endpoint degrades
  the result instead of failing it; for the embedding of the query see 14.3, "Searches
  before indexing". The database legs have a statement timeout of
  `search.db_timeout_ms` (default 5,000); a leg that times out fails the request with
  503, since a result without it would be misleading. A vector leg that finds its table
  locked by a rebuild does not time out but reports no hits (3.5).
- **Concurrency.** The lists of one request run in parallel, each on its own pooled
  connection and transaction, at most `search.leg_concurrency` (default 4) at a time.
  The request itself holds none meanwhile, nor during expansion, embedding and rerank:
  it takes one briefly to resolve the scope and one to read the results (1.5).
- **Caches.** Query embeddings, expansions and rerank scores are cached in process (LRU,
  sizes in configuration), which keeps the service free of local state that matters. A
  shared cache in the database is a later option if several replicas repeat the same
  queries.
- **Targets.** Without expansion and rerank, a median below 300 ms on the reference
  instance for the DELPHI corpus; with them, the model endpoint's latency dominates.
  Measured before defaults are fixed, not guaranteed by design.

### 13.11 Open points

0. **Common ranking against rank fusion per collection.** To be measured in the evaluation
   repository with the version before and the one after on copies of one database (3.7), for
   questions whose answers are in one collection and in several.
1. **Weights and sizes.** `k` 60, the original weight 2, `lex_k`, `vec_k` 50 and `fuse_k`
   30 follow qmd; the evaluation sets them, and the leg weights (default 1 and 1) and
   `protect_k` (default 0) with them. Whether protection still helps once rerank is on is
   for the evaluation to show; if not, it may become a rerank-off option only.
2. **Rerank prompt and blend.** The prompt, the 0 to 10 fallback and the position
   weights need the gateway test of `top_logprobs` (CLAUDE.md todo) and the evaluation.
3. **Exact search threshold.** `search.vec.exact_max` is a guess; measure exact against
   HNSW latency on the reference instance.
4. **`max_per_doc`.** 3 is a guess; agents reading outlines may prefer 1 with more
   documents.
5. **Shared caches** across replicas, if the deployment runs more than one.
6. **Rerank without logprobs.** The 0 to 10 answer of 13.8 for models that return no
   `top_logprobs`: a second prompt and a per-model flag. Not built (2026-12-05), since the
   reference endpoint returns logprobs; build it when a deployment needs such a model.

## 14. Configuration

### 14.1 Purpose and principles

Everything that differs between deployments is configuration: endpoints, model names,
credentials, sizes, weights and feature flags (CLAUDE.md "Config"). Written 2026-11-28;
proposed until the open points (14.9) are settled.

- **One model.** A single typed configuration object (Pydantic), read once at start-up and
  validated completely before the service accepts requests. Unknown keys are errors, so a
  misspelt key does not silently fall back to a default. A change needs a restart; there
  is no reload.
- **Generic defaults.** Defaults suit local development: PostgreSQL on localhost and no
  model endpoint. No CERN or institute value is a default in code; those live in the
  example files of the repository and in deployment packages (8.6).
- **Runs on PostgreSQL alone.** With no model endpoint configured, the service runs
  lexical search only: indexes have no vector leg, and expansion and rerank are off.
  Every model stage is an addition, never a requirement.
- **Secrets are separate.** API keys, database passwords and signing keys never appear in
  the configuration file, in `/info`, in logs or in the config hash.

### 14.2 Sources

In increasing priority:

1. **Defaults** in code (14.4).
2. **A YAML file** at the path in `PG_RETRIEVE_CONFIG` (default none). On OpenShift this
   is a ConfigMap. Values may reference the environment as `${NAME}` or
   `${NAME:-default}`; a reference to an unset variable without default is an error.
3. **Environment overrides** for any key, as `PGR_` plus the key path in capitals with
   `__` between levels: `PGR_SEARCH__RRF__K=40`. Meant for tests and quick changes, not
   as the main way to configure. Only variables with `__` are overrides, since every
   top-level key is a section; `PGR_MODEL_API_KEY` is therefore a secret, never a key.
   The value is read as YAML (`40`, `true`, `[a, b]`). An override whose section does
   not exist is an error, like an unknown key in the file.
4. **Secrets** by name, each from an environment variable or, with the suffix `_FILE`,
   from a file (a mounted Kubernetes secret): `PGR_MODEL_API_KEY` or
   `PGR_MODEL_API_KEY_FILE`. The configuration refers to a secret by name
   (`api_key_secret: PGR_MODEL_API_KEY`), never by value.

The database connection also honours the libpq variables (`PGHOST`, `PGPORT`, `PGUSER`,
`PGDATABASE`, `PGPASSWORD`, `PGSSLMODE`), so the same environment file serves `psql`, the skills
and the service.

### 14.3 Models

Models are declared once, by name, and referred to by name from indexes and stages.

```yaml
models:
  endpoints:
    gateway:
      base_url: ${MODEL_BASE_URL}  # the OpenAI base URL, usually ending in /v1
      api_key_secret: PGR_MODEL_API_KEY
      timeout_ms: 30000
      max_concurrency: 8          # requests in flight to this endpoint
  embedding:
    gemma:
      backend: openai
      endpoint: gateway
      model: embeddinggemma-300m  # the name the endpoint knows
      repository: google/embeddinggemma-300m
      revision: <commit or tag>
      dimension: 768
      normalise: true             # L2-normalise vectors before storing
      query_prefix: "task: search result | query: "
      document_prefix: "title: {title} | text: "
      max_input_tokens: 2048
      batch_size: 64
  chat:
    small:
      backend: openai
      endpoint: gateway
      model: <chat model>
      max_tokens: 256
      temperature: 0
      extra_body:                 # merged into every request body, endpoint-specific
        chat_template_kwargs: {enable_thinking: false}
  # A self-hosted server is one more endpoint, here a vLLM next to a GPU worker:
  #   endpoints:
  #     worker: {base_url: http://localhost:8000/v1, api_key_secret: null}
  #     rerank: {base_url: <vLLM base URL>, routes: [rerank]}
```

- **Fingerprint.** An embedding model's fingerprint is the first 16 hex digits of the
  SHA-256 of the canonical JSON of `repository`, `revision`, `dimension`, `normalise`,
  `query_prefix` and `document_prefix`. The backend, endpoint and serving name are not
  part of it: vectors of the same model from the gateway and from a self-hosted
  server are meant to be interchangeable, which the compatibility check verifies (CLAUDE.md "Embedding
  compatibility"). An index stores the fingerprint and the full model entry (3.2); a
  configuration whose entry for that name has a different fingerprint leaves the index
  unusable for the vector leg until it is changed back or the index is rebuilt (3.5).
- **Prefixes** are configuration per model, never code (CLAUDE.md "Task prompts"). The
  values above are examples for EmbeddingGemma, not defaults.
- **Title placeholder (decided 2026-12-06).** `document_prefix` may contain `{title}`,
  for models trained with the title in their document prompt, such as EmbeddingGemma's
  `title: {title | "none"} | text: `. The service replaces every `{title}` with the
  document's title (9.2, 10.2), its runs of whitespace collapsed to one space, or with
  `none` where there is no document (a HyDE passage, 13.3). Nothing else in the prefix
  is interpreted: no other braces, no escapes. The template, not the filled text, is
  part of the fingerprint. `query_prefix` takes no placeholder; a configuration with
  `{title}` in it is rejected. With the placeholder the context line of 12.8 carries
  only the heading path. Whether the title in the prompt beats the context line is for
  the evaluation: a copy rebuilt with a fixed prefix is the comparison (3.7).
- **Dimension check.** At start-up the service embeds one short text per `openai`
  embedding model in use and compares the length with `dimension`. A mismatch makes the
  indexes using that model unavailable for the vector leg and is reported by `/ready`
  and `/info`; lexical search continues.
- **Base URL.** `base_url` is the OpenAI base URL as the OpenAI SDK takes it, version
  prefix included (usually ending in `/v1`); the client appends `embeddings`, `models`
  and `chat/completions`. Each endpoint has one HTTP client and at most
  `max_concurrency` requests in flight, shared by its models. A 5xx, a timeout
  or a connection error is retried by the queue (10.3), a 429 after a pause (below); any other 4xx, a response of
  the wrong shape, a vector count or dimension that does not match fails at once.
  Vectors are L2-normalised by the client when `normalise` is true, whatever the
  endpoint returns.
- **Endpoint check.** At start-up `GET {base_url}/models` must list every configured model of
  that endpoint; a missing model is reported the same way. An unreachable endpoint is a
  warning, not a failure: the service starts with the affected stages degraded.

**Searches before indexing (decided 2026-12-31).** Filling an index must not
slow searches down, even if it then takes longer.

The cause is most likely a queue at the endpoint, not in the service. `max_concurrency`
(default 8) is not reached: a queue worker has one call in flight, so the default of 4
workers leaves half of it free. A priority on that limit alone would change nothing. The
reference endpoint embeds about 2 chunks/s for us, and a query waits there behind the
chunks sent before it (`docs/cern-infrastructure.md`, "Embedding latency"). Even without
indexing, a few calls take several seconds. The rules therefore keep little indexing work
at the endpoint, and bound what a search waits for.

*Indexing gives way.* Every call through the endpoint client has a class: `query` (query
embedding, expansion, rerank) or `background` (the queue of 10.3). All other calls, such
as the start-up and compatibility checks, count as `query`.

- At most `background.max_concurrency` (default 1) background calls are in flight per
  endpoint. Queue workers still chunk and build lexical data in parallel.
- A background call starts only when no query call is in flight or waiting, and none has
  ended within `background.quiet_ms` (default 1,000), since searches often come in groups.
- So that steady searching cannot stop indexing, a background call that has waited
  `background.max_wait_ms` (default 10,000) as the next in line starts anyway.
- A call in flight cannot be taken back, so its size is what a query may wait for. The
  queue adapts its batch: it starts with 1 text, doubles up to the model's `batch_size`
  while a full batch takes less than half of `background.target_ms` (default 1,000), and
  halves when a call takes longer than that or fails for a reason that is retried. The
  size is kept per model and process, shared by the workers.
- Waiting happens before the call, without a database connection. It counts against the
  lease, so the worker renews `lease_until` with each batch. A service that stops gives
  the row back after the current batch, instead of finishing the document.

*Pause after a refusal (decided 2027-01-01).* A shared endpoint may limit the calls or
tokens per time and refuse the rest with HTTP 429. Going on with the next document only
brings the next refusal, and would use up the attempts of one document after another.

- After a 429 the queue makes no call to that model for `background.pause_ms` (default
  10,000). Each further refusal after a pause doubles it, up to `background.pause_max_ms`
  (default 300,000). The first answered call of the queue sets it back.
- A `Retry-After` header, in seconds or as a date, makes the pause longer when it asks for
  more, also beyond `pause_max_ms`, but at most one hour. It never makes it shorter.
- Every pause is lengthened by a random part of up to 20%, so that replicas and other
  services do not come back at the same moment.
- Calls already waiting for their turn are not sent. Several refusals of calls sent before
  the pause count once.
- The refused call may be a search's: the limit is shared, so indexing makes room.
  Searches themselves never wait for the pause. A refused query embedding leaves the
  vector leg `unavailable`, as any failed one. Refusals of a chat model do not count, as
  its limit may be a different one.
- Documents are not marked `failed` for this, however long it lasts. The service logs a
  warning for each pause, and `GET /collections/{c}/index` has `embedding_paused_s`, the
  seconds left (0 without a pause) in the replica that answers.

*A search waits a bounded time.* The endpoint's 30 s is longer than `search.timeout_ms`, so
without a timeout of its own a slow query embedding would fail the search with 503 instead
of leaving it lexical (13.10).

- `search.embed.timeout_ms` (default 5,000): after it the vector leg is `unavailable`, as
  for a failed embedding, and the lexical leg answers. A request with only vector queries
  gets 503 `model_unavailable`.
- `search.embed.second_try_ms` (default 1,000, null: off): a query embedding without an
  answer by then is sent once more, and the first answer counts. The other call is
  cancelled. A second try is sent only while the endpoint's limit has room.

```yaml
models:
  endpoints:
    gateway:
      background: {max_concurrency: 1, quiet_ms: 1000, max_wait_ms: 10000, target_ms: 1000,
                   pause_ms: 10000, pause_max_ms: 300000}
search:
  embed: {timeout_ms: 5000, second_try_ms: 1000}
```

Consequences and limits:

- Bulk loads through the server become slower while people search, and a little slower
  otherwise; on the reference endpoint, where one chunk took over 1 s, the batch would
  mostly stay at 1. Large loads belong to a worker (10.4), which does not use this endpoint. An
  endpoint with a GPU of its own can raise `background.max_concurrency`.
- The rules hold per process. Replicas do not see each other's searches; with several,
  each keeps its own background limit and its own pause.
- Calls of other users of the endpoint are outside our control; only the timeout and the
  second try help against them.
- `background` does not change results and stays out of the config hash (14.6);
  `search.embed` enters it, like the other search timeouts.
- The spans of model calls carry the class (`pg_retrieve.background`, 15), so the effect
  can be seen.

Not proposed: a fixed number of calls per time, which is too slow on a fast endpoint and
too fast on a busy one; and chunks of several documents in one call, which raises the
throughput little here and makes each call longer.

The second try was accepted for a shared endpoint: in the idle measurement it would have
added 2 calls to 50. The defaults held in a first check on a deployment (0.7.0,
`docs/cern-infrastructure.md`).

**Self-hosted models (decided 2026-12-05).** There is one model backend, `openai`. A
model we run ourselves is served by vLLM with its OpenAI-compatible server and is
configured as one more endpoint; there is no in-process backend, no GGUF loader and no
`llama-cpp-python` dependency (this replaces the `local` backend of CLAUDE.md). The
reasons:

- vLLM serves the original Hugging Face weights, so a self-hosted copy of a gateway
  model is far more likely to pass the compatibility check than a quantised GGUF.
- It batches requests on the GPU (continuous batching), which bulk embedding and
  re-embedding need.
- It serves embedding, chat and cross-encoder models alike (`/v1/embeddings`,
  `/v1/chat/completions`, a rerank route), so the worker, the qmd expansion model and
  the cross-encoder fallback use the clients the service already has.
- ml.cern.ch serves models with KServe, whose Hugging Face runtime runs vLLM
  (`docs/cern-infrastructure.md`).

Rules:

- `backend` is optional and `openai` is its only value; the key stays so that a
  backend for another API can be added. A configuration naming `local`, or with a
  `models.local` section, is rejected.
- An embedding model without `endpoint` is one the service never calls, typically
  served by vLLM next to a worker: its indexes are filled by workers only (10.4), and
  its query vectors cannot be made here, so its vector leg is unavailable on this
  service. A chat model needs an endpoint.
- An endpoint may declare `routes` beyond the OpenAI ones (only `rerank` so far, 13.8).
- A self-hosted endpoint is a destination like any other: content goes only to the
  endpoints in configuration (CLAUDE.md "Licensing"). The worker's server runs on the
  worker's host, so the worker sends text nowhere new; an endpoint the service calls
  must be on premises where the deployment requires it, as at CERN.
- The serving precision and dtype are not part of the fingerprint; the compatibility
  check decides whether the vectors are interchangeable.
- For a CPU-only machine (a laptop, CI, a small evaluation), llama.cpp's
  `llama-server` offers the same OpenAI routes for GGUF models and is used the same way:
  it is a configuration choice, not code. Its quantised vectors are unlikely to match
  the gateway's, so it suits a collection of its own.

**Compatibility check (decided 2026-12-06).** Vectors of one model entry made by two
servers, such as the gateway and a vLLM next to a worker, may only meet in one index
when they agree. The fingerprint cannot tell: it covers the entry, not how a server
serves it. The check embeds the same inputs through both servers and compares the
vectors.

- **Service side.** `POST /collections/{c}/index:embed` (`write`, as filling
  needs) takes `{"inputs": ["...", ...]}` and returns `{"model", "fingerprint",
  "vectors"}`: the inputs embedded through the service's endpoint for the index's
  model, exactly as given (the caller has added the prefixes, as for every embedder),
  and normalised as the entry says. At most `embed.check_max_texts` inputs (default 32)
  of at most `embed.check_max_chars` characters each (default 20,000), else 422. 409
  `not_callable` when the server cannot call the index's model (10.3), 422 for a
  lexical-only index, 502 `model_error` when the endpoint fails. Inputs go only to the
  configured endpoint, as every write's chunks do (CLAUDE.md "Licensing").
- **Byte-identical inputs.** Both servers get the same strings, with the prefixes
  already in them. A server that adds a prefix of its own, or that truncates, pools or
  normalises differently, therefore fails the check; this is how the open question of
  `docs/cern-infrastructure.md`, whether the gateway adds task prefixes, is answered.
- **The command.** `pg-retrieve embed-check <collection> [--embed-url URL]
  [--embed-model NAME] [--samples N] [--min-cosine X] [--json]`, with the same URL,
  token and key settings as `fill` (10.4). It takes the model entry from the index as
  `fill` does, picks `--samples` documents (default 16) spread evenly over the index's
  documents in `doc_id` order, in any state, and builds two inputs from each: a
  document input (its middle chunk, as 12.8 embeds it) and a query input (the query
  prefix and the document's title). It embeds them through both servers, in requests
  within the service's limit. Unlike `fill`, it accepts an index made with another
  version of the chunker and cuts the samples with its own: both servers get the same
  inputs either way, and the check must be possible before the rebuild that brings in
  the new version (3.5).
- **Verdict.** The cosine of each input's two vectors. The check passes when the lowest
  is at least `--min-cosine` (default 0.99). The report gives the lowest and mean cosine
  for documents and for queries, the three worst inputs by `doc_id`, and, for
  information, how often a query's nearest sample document is the same with both
  servers' vectors. The repository, revision and fingerprint of the entry and the
  model names both servers report are printed with it, so the result can be recorded
  (14.9 item 2); `--json` prints the same as one JSON object. Exit 0 when it passes, 1
  when it fails or a server cannot be used, 2 for usage and settings.
- **The threshold** is a starting value, to be revisited with the first real pair of
  servers (14.9 item 4): float32 against bfloat16 serving of one model is expected well
  above 0.999, a different revision, pooling or prompt well below 0.99.
- **In the worker.** `fill` runs the check with 8 samples before any work when the
  service can call the index's model, and stops (exit 1) when it fails; `--skip-check`
  turns it off. When the service answers `not_callable`, the index is filled by
  workers only, nothing is compared, and `fill` says so and goes on.
- **Not stored.** The service keeps no record of a check; it is stateless (14.9 item
  3). The JSON output is the record.

### 14.4 Keys and defaults

Every key the other sections name, with its default. Sizes in characters, times in
milliseconds unless the name says otherwise.

```yaml
server:
  host: 0.0.0.0
  port: 8080
  public_url: http://localhost:8080   # scheme and host; used in links
  path_prefix: ""                     # e.g. /api, before /v1 (11.1)
  cors_origins: []
  log_level: info
  log_format: json                    # or text

database:
  schema: retrieve                    # the service's own schema (9.2, 9.4); not pg_*
  migrate: auto                       # or check: refuse to start with pending migrations (9.4)
  pool_min: 1
  pool_max: 10
  statement_timeout_ms: 30000         # default for statements outside search

auth:                                 # sections 1.3, 1.4, 1.10
  providers: [token]                  # token, oidc, header; tried in order
  issuers: {}                         # name: {discovery, audiences, algorithms, leeway,
                                      #        timeout_ms, name_claim, email_claim,
                                      #        username_claim,
                                      #        groups: [...]} (1.10, 1.12)
  groups: [static]                    # sources for every principal (1.4, 1.12)
  oidc_cache_size: 10000              # verified JWTs remembered until exp (1.12)
  static_file: null                   # YAML group mapping for the static source
  header_name: X-Forwarded-User       # the subject header of the header provider (1.3)
  admins: []                          # principal subjects and groups (1.2, 1.7)
  token_default_days: 90
  token_max_days: 365
  group_cache_ttl: 300                # seconds
  claim_max_age: 604800               # seconds
  lookup_stale_max: 86400             # seconds

access:
  restricted_text:                    # 1.13
    enabled: false
    field: rights                     # a keyword field of the collection's profile
    open: null                        # required when enabled: values that mean open, e.g. [cc0, cc-by]
    snippet_chars: 200

index:                                # 3.1; until 0.7 all were under `defaults`
  embedding: null                     # of all collections: a name from models.embedding, or null
  normaliser: none                    # of all collections: or physics (2)
  lexicon: null                       # of all collections: an exact version, e.g. physics@1
  lexical_backend: auto               # of all collections: auto, tsvector or pg_textsearch (6.2)
  defaults:                           # for the index of a new collection (3.3)
    chunker: markdown
    chunker_options: {}               # section 12.4; empty means the chunker's defaults
  vector_type: halfvec                # or vector (9.2)
  chars_per_token_min: 1.8            # for the model-limit check (12.8)

lexical:
  ranker: ts_rank_cd                  # or bm25 (6.2)
  bm25: {k1: 1.2, b: 0.75, max_candidates: 20000, refresh_interval_s: 600,
         check_interval_s: 30, refresh_timeout_s: 600}
lexicon:
  max_bytes: 1048576

ingest:
  max_chars: 20000000
  prune_max_fraction: 0.2
  embed_concurrency: 4                # queue workers per service instance; 0: none (10.3)
  lease_s: 600                        # how long a queue claim lasts (10.3)
  retry_base_s: 30                    # first retry delay, doubled per attempt (10.3)
  max_attempts: 5                     # then the row is failed (10.3)
embed:
  cache: true                         # vector reuse by chunk text (10.3)
  check_max_texts: 32                 # inputs per compatibility check request (14.3)
  check_max_chars: 20000              # characters per input of that request (14.3)
chunks:
  history_days: 30
changes:
  retention_days: 30

search:
  timeout_ms: 15000
  db_timeout_ms: 5000
  leg_concurrency: 4
  original_weight: 2
  lex_k: 50
  vec_k: 50
  fuse_k: 30
  snippet_chars: 300
  max_per_doc: 3
  limit_max: 50
  rrf: {k: 60, top_bonus: 0, leg_weights: {lex: 1, vec: 1}, protect_k: 0}
  vec: {ef_search: 100, max_scan_tuples: 20000, exact_max: 5000}
  embed: {timeout_ms: 5000, second_try_ms: 1000}  # of a query; second_try_ms null: off (14.3)
  expand:
    enabled: false
    backend: prompt                   # or qmd
    model: null                       # a name from models.chat
    prompt: expand_default            # a prompt name (14.5); profiles may choose another (7.5)
    max_lex: 2
    max_vec: 2
    hyde: false
    timeout_ms: 3000
  rerank:
    enabled: false
    backend: llm                      # or cross-encoder
    model: null                       # models.chat for llm; for cross-encoder a model
                                      # on an endpoint with the rerank route
    prompt: rerank_default
    max_chars: 2000
    concurrency: 4
    timeout_ms: 5000
    blend: position                   # or replace
    position_weights: [[3, 0.75], [10, 0.6], [null, 0.4]]
  cache:                              # in-process LRU sizes (13.10)
    query_embeddings: 10000
    expansions: 2000
    rerank_scores: 50000

mcp:
  path: /mcp                          # full path, without server.path_prefix (11.1)
  max_chars: 12000
  allowed_hosts: []                   # Host values accepted on the endpoint; empty: no check
  allowed_origins: []                 # Origin values accepted; empty: no check
  instructions: ""                    # appended to the generic server instructions (4.3)
  collection_instructions: {}         # name or prefix/*: text, only for its readers (4.3)

telemetry:                            # section 15; the exporter uses the OTEL_* variables
  capture_content: false              # query and prompt text in spans and logs (15.5)
  metrics: true
  logs: false                         # also export logs over OTLP (15.4)

extensions:
  enabled: []                         # entry point names of in-process packages (8)
```

- Defaults that the evaluation should be able to change per request (13.1) are the
  request's default, not a ceiling. Ceilings are separate keys (`search.limit_max`).
- `expand.enabled` and `rerank.enabled` default to off, because they need a model; a
  deployment turns them on with a model name.

### 14.5 Prompts

The expansion and rerank prompts are text with a name and a version, shipped with the
package as defaults and overridable by configuration:

```yaml
prompts:
  expand_physics:
    version: 1
    text: |
      ...
```

The name and version, not the text, go into caches (13.3, 13.8) and the config hash, so
changing a prompt means changing its version. The shipped prompts are merged under the
configured ones: a configured prompt with the same name replaces the shipped one, and
the effective set is what `/info` and the config hash show. A prompt referenced by an enabled stage
but not defined is a start-up error. The package ships `expand_default` and
`rerank_default` with the stages that use them (13.3, 13.8).

### 14.6 The config hash and `/info`

- The **config hash** is the first 16 hex digits of the SHA-256 of the canonical JSON of
  the effective configuration sections that can change results: `models` (without
  endpoints' URLs and secrets), `index`, `lexical`, `search`, `prompts` (names and
  versions), `access.restricted_text` (1.13) and `extensions`. Hosts, pools, timeouts of the database, logging and auth do
  not enter it, so moving the service does not change the hash; `search.timeout_ms` and
  the other search timeouts do enter it, because a timeout changes a result.
- `/info` (11.6) returns the hash and those sections in full, secrets removed, so an
  evaluation run records the configuration it measured, not only its hash.

### 14.7 Health

- `GET /health`: the process is alive. No database call; for the platform's liveness
  probe.
- `GET /ready`: the database answers and the migrations are current. Model endpoints do
  not make the service unready; their state is in the body (`ok`, `degraded` with the
  reason), so the platform keeps routing lexical search to it.

### 14.8 Example files

The repository keeps two example files, the only place reference values appear:

- `.env.example`: the libpq variables, `MODEL_BASE_URL`, `PGR_MODEL_API_KEY` and
  `PG_RETRIEVE_CONFIG`, with CERN values in comments (CLAUDE.md "Config").
- `config.example.yaml`: the keys of 14.4 with the CERN choices filled in (gateway
  endpoint, the embedding model once chosen, physics normaliser), referring to the
  environment for URLs and secrets.

The skills `probe-model-endpoint` and `check-postgres-target` read the same variable
names. Today's `.env.example` names (`MODEL_API_KEY`, `EMBED_MODELS`, `CHAT_MODEL`) are
replaced by these when the configuration is implemented.

### 14.9 Open points

1. **Loader.** pydantic-settings was confirmed on 2026-11-28 but dropped on 2026-11-29 when
   the loader was written: its environment source parses JSON rather than YAML, accepts
   single-level variables, ignores unknown sections and always reads `os.environ`, so
   every rule of 14.2 had to bypass it. The loader is Pydantic models plus PyYAML and
   about a hundred lines for the file, the `${NAME}` references, the overrides and
   the secrets.
2. **Fingerprint of gateway models.** The gateway does not document the revision,
   pooling or normalisation it serves (`docs/cern-infrastructure.md`). Until it does, the
   `repository` and `revision` of a gateway model are what the compatibility check
   matched, recorded by hand. For `embeddinggemma-300m` that is commit `57c266a7`
   (2026-12-19).
3. **Several instances.** Configuration is per instance. Whether two instances sharing a
   database must have the same `models` and `index` sections, and how that is checked,
   is open until a deployment runs more than one.
4. **vLLM on a T4.** The Turing, float32 and throughput questions were answered on
   2026-12-15 (`docs/cern-infrastructure.md`, "vLLM on a T4"), and on 2026-12-19 a
   worker pod passed `embed-check` and `fill` against a service on PaaS, with cosines
   above 0.99999 for float32 serving against the gateway; the KServe question and
   whether PaaS can reach a model served on ml.cern.ch remain. To check before the worker is built: that the vLLM version deployed
   still supports Turing GPUs and with which attention backend; that EmbeddingGemma,
   which is documented as unreliable in float16, runs in float32 on a T4 (the T4 has no
   bfloat16) and at what throughput; whether KServe's Hugging Face runtime on ml.cern.ch
   serves embedding and rerank models or a custom runtime with the vLLM image is needed
   (`docs/cern-infrastructure.md`); and whether the service on OpenShift PaaS can reach
   a model served there.

## 15. Observability

### 15.1 Purpose and principles

Decided 2026-11-29. Traces, logs and metrics must make one request explainable end to
end: from the agent's tool call (`pg-retrieve-agent`) through the core's search stages to
the model endpoint, and back.

- **OpenTelemetry.** Traces and metrics use the OpenTelemetry API and SDK, exported with
  OTLP over HTTP; spans of model calls follow the OpenTelemetry GenAI semantic
  conventions (`gen_ai.*`). The backend is deployment configuration (15.6).
- **Off without a collector.** With no OTLP endpoint configured, nothing is exported and
  the cost is negligible; logs still go to standard output.
- **Ids and numbers only, by default.** Telemetry carries identifiers, counts, sizes,
  timings and states, never content. Content is query text, expanded queries, HyDE
  passages, chunk and document text, prompts and completions. Sending it to a telemetry
  backend would be a second outbound destination for corpus content (CLAUDE.md
  "Licensing"), and queries are personal data. Capturing it is opt-in (15.5).
- **Same rules in every signal.** Spans, span events, logs and metric labels follow the
  same content rule. The audit table (1.8) is separate and unchanged.

### 15.2 Trace context

- The service accepts W3C trace context (`traceparent`, `tracestate`) on every HTTP and
  MCP-over-HTTP request and continues that trace; without one it starts a new trace. The
  stdio MCP client (4.2) forwards its context in the same headers: it reads the
  OpenTelemetry environment carrier (`TRACEPARENT`, `TRACESTATE`) of the process that
  started it and sends it with every request of the session, so all its calls are
  children of that context. A `TRACEPARENT` that is not a valid W3C value is ignored
  with a warning on stderr (decided 2026-12-05).
- Outgoing calls to the model endpoint carry `traceparent`, so a model server that
  traces sees the same trace.
- Every response carries the trace id in the header `X-Trace-Id`, and the search
  response carries `trace_id` in the body (13.9), so the evaluation can record it for
  every result it scores.

### 15.3 Spans

| Span | Where | Attributes beyond the HTTP ones |
|---|---|---|
| HTTP server span | every request | route, status, principal id (the numeric `principals.id`, never name or email), token label, the agent token's id when one is sent (1.13) |
| `search` | 13 | collections, index fingerprints, mode, stage switches, `limit`, number of lex and vec queries and their lengths, hit count, config hash |
| `search.expand`, `search.lex`, `search.vec`, `search.fuse`, `search.expand_hits`, `search.rerank` | 13.3 to 13.8 | candidates in and out, cache hit, stage status (`ok`, `partial`, `failed`, `skipped`), whether a vector list was cut short |
| `embeddings <model>`, `chat <model>` | model backends | GenAI attributes: `gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, batch size, retries, error type |
| `document.put`, `document.delete`, `chunks.batch`, `embed.job` | 10 | collection, `doc_id`, version, chunk count, characters, state before and after |
| `migrate` | 9.4 | versions applied |

- Hits are recorded as ids on the `search` span: the final `chunk_id`s in rank order,
  capped at `limit`, so a trace shows what an answer was built from without the text.
- Database statements are not instrumented one by one; each stage span covers its own
  queries.
- Sampling is parent-based, so the agent's sampling decision holds for the whole chain;
  without a parent everything is sampled (the traffic is small).

**Settled when implementing (2026-12-05).**

- `search.lex` and `search.vec` are one span per list (one query on one index), so a
  slow index or a cut-short vector list is visible on its own; they run in parallel
  under `search`. `search.expand`, `search.fuse` and `search.rerank` are one span each;
  `search.expand_hits` appears only when the request asks for it.
- A stage span's `pg_retrieve.stage.status` is `ok`, `partial`, `failed` or `skipped`;
  the response's `off` and `unavailable` are both `skipped` there, with
  `pg_retrieve.stage.reason` saying which.
- Attribute names are `pg_retrieve.*` for the service's own (`pg_retrieve.collections`,
  `pg_retrieve.fingerprints`, `pg_retrieve.search.*`,
  `pg_retrieve.candidates.in` and `.out`, `pg_retrieve.cache_hits`) and the GenAI names
  for model calls. With `telemetry.capture_content`, the `search` span adds the query
  and the lex and vec queries that ran, and model spans add `gen_ai.input.messages` and
  `gen_ai.output.messages` (chat) as JSON; embedding inputs are never recorded.
- Model spans (`embeddings <model>`, `chat <model>`, kind client) are made by the
  `openai` backend for every call, with `gen_ai.provider.name` `openai`, the serving
  model name, the token usage the endpoint reports and `error.type` on failure. Calls
  from the embedding queue have no parent span until `embed.job` exists.
- Outgoing model requests carry `traceparent` (and `tracestate`) of the model span.
- The `document.*`, `chunks.batch`, `embed.job` and `migrate` spans are not built yet.

### 15.4 Logs

- One JSON object per line on standard output (`server.log_format: json`), or text for
  local development. With `telemetry.logs` on and an OTLP logs endpoint configured, the
  same records are also exported through OTLP, for platforms that collect logs that way
  rather than from standard output. Fields: time, level, logger, message, `trace_id`, `span_id`,
  principal id, route, status and duration where they apply.
- One access line per request. Model-call failures, degraded stages, migrations, index
  state changes and start-up checks (14.3, 14.7) are logged with the same ids as their
  spans.
- The content rule of 15.1 applies: a failing query is logged by its trace id and
  sizes, not its text, unless capture is on.

### 15.5 Content capture

`telemetry.capture_content` (default `false`). When `true`, spans and logs also carry the
query, the lex and vec queries that ran, expansion output, and prompts and completions
of model calls (GenAI events); never document or chunk text beyond what a prompt to the
model contains. It is meant for debugging on a deployment whose collector is on the
same premises as the model endpoint, with a short retention. The deployment is
responsible for that; `/info` reports the setting so an evaluation knows it.

Prompts to the rerank and hit-expansion models contain chunk text, restricted text
included (1.13). On a deployment with restricted text, `capture_content` therefore
copies restricted text to the collector: keep it off there, or treat the collector and
its retention as part of the same licensed processing.

### 15.6 Configuration

- The exporter is configured by the standard OpenTelemetry variables, which the SDK
  reads itself, as the database connection honours the libpq variables (14.2):
  `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS` (credentials, a secret),
  `OTEL_SERVICE_NAME` (default `pg-retrieve`), `OTEL_RESOURCE_ATTRIBUTES` (deployment
  name, environment) and `OTEL_TRACES_SAMPLER`. No exporter endpoint means no export.
- Each signal can go to its own receiver with the per-signal variables
  (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `..._METRICS_ENDPOINT`, `..._LOGS_ENDPOINT` and
  their `_HEADERS`), because a platform may take metrics and logs but not traces.
- The service's own keys are only `telemetry.capture_content`, `telemetry.metrics` and
  `telemetry.logs` (14.4). None enters the config hash (14.6).
- **Backend.** Any OTLP receiver: an OpenTelemetry Collector forwarding to Grafana Tempo,
  Loki and Prometheus (Mimir), Jaeger, or a self-hosted Langfuse or Phoenix, which read
  the GenAI conventions. At CERN, MONIT takes OTLP metrics and logs into Mimir and
  OpenSearch behind Grafana, but has no traces backend (`docs/cern-infrastructure.md`).

### 15.7 Metrics

With `telemetry.metrics` on (default on; exported only when an endpoint is configured):
request count and duration per route and status; duration per search stage; model call
duration, tokens and errors per model; embedding jobs queued and running; documents per
index state (10.3); pool connections in use. Labels are routes, stages, models,
collections and states, never principals or content.

### 15.8 The agent loop

The agent loop belongs to `pg-retrieve-agent` (8.6), which traces a turn as one trace with
spans for each model call, tool call and context change, under the same content rule.
Its design is in `docs/amaldi-agent-design-notes.md` until that repository exists. The
core's part is to continue the agent's trace (15.2), so a core search appears inside the
agent's tool-call span.

### 15.9 Decisions taken

- OpenTelemetry for traces and metrics, OTLP over HTTP, GenAI conventions for model
  spans (decided 2026-11-29).
- Ids and numbers only by default; content capture is opt-in per deployment (decided
  2026-11-29).
- The backend is configuration. For CERN, metrics and logs go to MONIT; traces need a
  separate receiver, not chosen yet.

## 16. Container image

### 16.1 Purpose and principles

- One image for every deployment, published by this repository. It holds the core and
  the `ldap` extra, nothing specific to a site: no CA certificates beyond the system
  bundle, no configuration, no models. Deployment packages layer on it (8.6).
- Everything comes from the environment, as 14.2 says: the YAML file through
  `PG_RETRIEVE_CONFIG` (a mounted ConfigMap), secrets as variables or `_FILE` mounts,
  the database through the libpq variables. The image keeps no state and writes
  nothing at run time.
- One process per container. The service scales by replicas, each running its own
  embedding-queue workers (10.3); there are no Uvicorn worker processes.
- The reference platform is OpenShift (CERN PaaS), which runs a container under a
  random UID in group 0; any Kubernetes or a plain `podman run` must work as well.

### 16.2 Build (decided 2026-12-05)

- `Containerfile` at the repository root, two stages, both on `python:3.14-slim`
  (Debian). Python 3.14 is the newest version with a year of bugfix releases and
  wheels for every compiled dependency (bonsai, psycopg-binary, cryptography,
  pydantic-core); CI tests 3.12 to 3.15, and the image runs a version CI tests.
  `requires-python` stays `>=3.12` for the library.
- The build stage copies the `uv` binary from its official image and runs
  `uv sync --locked --no-dev --no-editable --extra ldap` into `/app/.venv`, with
  bytecode compiled. Dependencies are installed from `uv.lock` in a layer of their
  own, before the source is copied, so a code change does not reinstall them.
- The runtime stage copies only `/app/.venv`: no uv, no compiler, no source tree, no
  tests. It installs no packages: the base image already has `ca-certificates`, with
  `update-ca-certificates` for deployment layers (checked 2026-12-05 on Debian 13), so
  the build needs no `apt-get` and also works with rootless Podman.
- The image is built for `linux/amd64` only: bonsai publishes Linux wheels for x86_64
  only, and the reference platforms are x86_64.

### 16.3 Runtime

- User `pg-retrieve`, UID 10001, primary group 0. Everything under `/app` is owned by
  root, group-readable and not writable, so the image runs the same under its own UID,
  under OpenShift's random UID, and with a read-only root filesystem.
- `ENTRYPOINT ["pg-retrieve"]`, `CMD ["serve"]`. The same image runs `pg-retrieve
  migrate` (a Job or an init container), the auth CLI and `pg-retrieve ingest`.
- Port 8080 (`server.port`), declared with `EXPOSE`. Environment: `PYTHONUNBUFFERED=1`,
  `PYTHONDONTWRITEBYTECODE=1`, and `SSL_CERT_FILE` (below). Logs are JSON lines on
  standard output (15.4).
- Python is PID 1. Uvicorn stops on `SIGTERM` after the requests in flight; the
  service starts no subprocesses, so no init process is needed.
- No `HEALTHCHECK` in the image: the platform probes `/health` (liveness) and `/ready`
  (readiness), as 14.7 describes.
- Migrations: `database.migrate: auto` suits a single replica and development. With
  several replicas, set `check` and run `pg-retrieve migrate` as a Job before the
  rollout (9.4).

### 16.4 Trusted certificates

Every outgoing TLS connection trusts one bundle, the system bundle of the image at
`/etc/ssl/certs/ca-certificates.crt`:

- The image sets `SSL_CERT_FILE` to it, so httpx (OIDC discovery and keys, the model
  endpoint, Authentik) uses it instead of certifi's bundle.
- The `ldap` source uses `ca_file` when set, else `SSL_CERT_FILE`, else libldap's
  default (1.12). bonsai's bundled libldap looks for the system bundle where the
  manylinux build put it, which on Debian is not where the bundle is, so the fallback
  matters.
- The database connection is libpq's: it verifies the server only with
  `PGSSLMODE=verify-ca` or `verify-full`, against `PGSSLROOTCERT`. The image does not
  set `PGSSLROOTCERT`, because a root file present makes libpq verify even under
  `require`; a deployment that wants verification sets both, usually to the same
  bundle.
- A deployment whose servers use a private CA (CERN's) adds it to the bundle in its
  own layer (`COPY` the certificate to `/usr/local/share/ca-certificates/` and run
  `update-ca-certificates`), or mounts a bundle and points `SSL_CERT_FILE` at it.

### 16.5 Publishing (decided 2026-12-05)

- Registry: `ghcr.io/<owner>/pg-retrieve`, the GitHub owner of the repository, pushed
  by the release workflow with the workflow's own token.
- On a tag `v<version>`, the release workflow builds, runs the smoke test (16.6) and
  pushes `<version>`, `<major>.<minor>` and `latest`, with build provenance and an SBOM
  attached. Only release tags publish; there are no images of unreleased commits.
- OCI labels: `org.opencontainers.image.source`, `.version`, `.revision`, `.licenses`
  and `.title`.
- On every push and pull request, CI builds the image and runs the smoke test without
  pushing.

### 16.6 Smoke test

A script, `scripts/test-image.sh`, run by CI on the built image against the CI database:

- `pg-retrieve --help` runs, and the process is not root.
- The service starts under an arbitrary UID in group 0 with a read-only root
  filesystem and `database.migrate: auto`; `/health` and then `/ready` answer 200
  within a minute.
- `SSL_CERT_FILE` names a file that exists.

### 16.7 Layering for deployment packages

A deployment package builds `FROM ghcr.io/<owner>/pg-retrieve:<version>` and adds what
is its own: its Python package (installed into `/app/.venv` with uv copied in from its
image for that step), a CA certificate, example configuration. It never changes the
entrypoint's meaning. Configuration and secrets still come from the platform, not the
image.

### 16.8 Open points

1. **Base image updates.** The tag `python:3.14-slim` moves with Debian and Python
   patch releases; each release build takes the current one. Pinning by digest with
   automated update PRs (Dependabot or Renovate) would make builds repeatable; not
   decided.
2. **Image signing.** Provenance and an SBOM are attached; signing with cosign is not
   decided.
3. **arm64.** Only when bonsai publishes arm64 wheels or a deployment needs it.

## Appendix A. Scientific profile and the DELPHI mapping

This appendix covers the core part of the profile. It is DELPHI-specific and belongs to
the deployment package `pg-retrieve-delphi` (8.6); it stays here as the worked example
until that repository exists. Element types, link kinds and the mapping of results,
references and the wiki are in appendix A of `docs/spec-knowledge.md`, for pg-retrieve-wiki.

### A.1 What the DELPHI corpus provides

Measured on 2026-11-19:

- Frontmatter: `authors`, `author_count`, `collaborations`, `report_numbers`, `doi`,
  `arxiv`, `inspire`, `cds`, `conferences`, `year`, `category`, `kind`, `languages`,
  `keywords`.
- `md/authors.jsonl`: per document an ordered author list (name, affiliations, some
  INSPIRE, ORCID and ROR ids) and, for theses, supervisors. 183,214 author entries; 351
  documents have more than 100 authors (up to 2,446).
- Per-document cards: `topics`, `detectors`, `data_years`, plus measurements and limits
  used only by pg-retrieve-wiki.

### A.2 The `scientific` profile

```
{
  "fields": {
    "year":           {"type": "int"},
    "kind":           {"type": "keyword"},
    "category":       {"type": "keyword"},
    "languages":      {"type": "keyword[]"},
    "authors":        {"type": "person[]"},
    "supervisors":    {"type": "person[]"},
    "collaborations": {"type": "keyword[]"},
    "keywords":       {"type": "keyword[]"},
    "topics":         {"type": "keyword[]", "from": "card.topics"},
    "detectors":      {"type": "keyword[]", "from": "card.detectors"},
    "data_years":     {"type": "keyword[]", "from": "card.data_years"},
    "title":          {"type": "text"}
  },
  "listing": {"fields": ["year", "kind", "languages"], "summary": "card.summary"},
  "aliases": {
    "doi":     {"from": "doi",            "normalise": ["trim", "lower", "strip_prefix:https://doi.org/"]},
    "arxiv":   {"from": "arxiv",          "normalise": ["trim", "lower", "strip_prefix:arxiv:", "replace:v[0-9]+$:"]},
    "report":  {"from": "report_numbers", "normalise": ["trim", "upper", "collapse_space"]},
    "inspire": {"from": "inspire"},
    "cds":     {"from": "cds"}
  },
  "wiki":      { ... }   // owned by pg-retrieve-wiki
}
```

A filter `authors: "Hamacher"` with `authors: {"max_len": 100}` finds a member's own
notes without every collaboration paper.

### A.3 DELPHI ingest mapping

- The ingest CLI merges `authors.jsonl` (names in order, supervisors) and the card
  (`topics`, `detectors`, `data_years`) into the metadata it posts. Affiliations and
  person ids are kept in the metadata as delivered but are not declared fields.
- With pg-retrieve-wiki enabled, it also posts results, limits, authors and references as
  pg-retrieve-wiki specifies (carried over from `docs/spec-knowledge.md` appendix A.3).
- **Pages.** Preferred source: page markers added upstream at export (10.7); the generic
  client converts them. Fallback until they exist: `pg-retrieve-delphi` reads the Docling
  JSON next to the Markdown, finds each text item's page (`prov[].page_no`) and maps it to
  a character offset in the Markdown by matching the item's text in order, and posts the
  result as `pages`. Items that cannot be matched are reported; a page none of whose
  items is found becomes an unknown stretch (9.2) from the end of the last item found
  before it, rather than a guessed boundary. Both routes give the same map, so the choice can be
  checked by running both on a sample.
