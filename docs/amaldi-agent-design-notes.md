# AMALDI chat agent: design notes

Status: planning notes from the discussion of 2026-11-27. Not a spec, and mostly **not
part of the core**: the agent loop and the output guard belong to the general package
`pg-retrieve-agent`, the chat frontend to `pg-retrieve-chat` (split on 2026-11-29, spec
8.6), both configured for DELPHI by `pg-retrieve-delphi`; only the public site is
DELPHI-specific. Where the text below says "agent loop", read `pg-retrieve-agent`; where
it says "frontend" or "AMALDI application", read `pg-retrieve-chat`. They are kept here
because they set requirements on the core and on `pg-retrieve-delphi` (`docs/spec.md`
section 8.6). Section 1 says which requirement lands where.

**The agent now has its own specification** (2026-12-24): `docs/spec.md` in
[pg-retrieve-agent](https://github.com/mbi-ai-dev/pg-retrieve-agent). For the agent loop,
its API, tools, conversations, context rules, output guard and tracing, that document is
authoritative; where these notes differ, it wins, and changes are made there. These notes
remain the background, and the source for what it does not cover yet:

- the attribution line for `cc-by` sources and its threshold, the header block of an
  offered document, and the "values may differ" remark for preprints (section 2);
- the `inspire(query)` tool and browsing the wiki (section 2);
- recall tests at large context sizes (section 2, "Model");
- the attributes of each span and event (section 4), of which the agent's spec names only
  the main ones;
- audience and access of the AMALDI deployment (section 5).

## 1. What this asks of pg-retrieve and its packages

| Note | Lands in | Status |
|---|---|---|
| Index and embeddings are a rebuildable cache; Git is the source of truth | core, `pg-retrieve-delphi` | already the design (CLAUDE.md "Assume embeddings can be recreated"). The ingestion chain reads from the Git checkout and must be re-runnable from scratch |
| Text as Markdown plus sidecar JSON with provenance, in a private GitLab repository (private with explicit members or an e-group, not "internal") | `pg-retrieve-delphi` | new input for its ingestion chain, next to the EOS tree of `docs/corpus.md`. Resolves part of the todo "Ingest source": a Git checkout is a fourth option beside EOS mount, copy and upload. Check the sidecar format against `docs/corpus.md` |
| Search over named collections (papers, notes, theses, wiki) with year and topic filters | core | covered (collections, spec 1; filters, spec 7) |
| `fetch(chunk_id)`: exact re-read by stable id | core | covered by `get_chunk` and stable chunk ids; the agent must be able to re-fetch the same ids without searching again |
| Clickable citations to a PDF page or table | core, `pg-retrieve-delphi` | needs page provenance, which is open (CLAUDE.md "Page markers"). Original PDFs stay on CERN storage, referenced from the sidecar |
| Wiki browsing: `read_wiki(path)`, `list_links(path)` | pg-retrieve-wiki | outside the core; `list_links` is pg-retrieve-wiki's `get_links` |
| `pin(chunk_id)`, context clearing, stubs with exact facts | AMALDI agent loop | not pg-retrieve. It needs only stable chunk ids and a stable way to name a fact's source |
| `inspire(query)` NL-to-SPIRES tool | AMALDI agent loop | not pg-retrieve, which never looks anything up outside itself (CLAUDE.md "Licensing") |
| Per-collection descriptions in the system prompt | AMALDI agent loop | covered: a collection has a `description` and `list_collections` returns it (spec 1, 4) |
| `rights: cc-by / cc0 / publisher / unknown` in the sidecar | `pg-retrieve-delphi` profile | a metadata field declared in the DELPHI profile (spec 7), returned with hits and usable as a filter. The core does not interpret it |
| Output guard (n-gram overlap, truncate verbatim runs over about 20 to 25 words) | AMALDI agent loop | **out of scope for the core**, which limits only the text it hands out (spec 1.13). Needs the licence field on every hit and the chunk text, both of which the core returns |
| Public Quartz site from GitLab Pages CI | AMALDI repository | outside pg-retrieve |
| Chat UI and MCP server open to eduGAIN accounts, from outside CERN | `pg-retrieve-chat`, `pg-retrieve-agent`, and the core for MCP | section 5 below |
| Tracing of the agent loop: model calls, tool calls, context changes, guard decisions | `pg-retrieve-agent` | section 4 below; the core continues the trace (spec 15.2) |
| Evaluation (multi-hop DELPHI questions, full context against lag-by-one clearing and pointer re-fetch) | the evaluation repository | not here (CLAUDE.md "Evaluation lives in a separate repo"). The per-request stage switches and `/info` already serve it |

## 2. Brief as received

### Context

- AMALDI is the DELPHI knowledge base (papers, DELPHI Notes, theses, talks) for humans and
  AI agents.
- Text corpus: Markdown plus sidecar JSON (provenance) in a private CERN GitLab repository.
- Retrieval backend: pg-retrieve (hybrid BM25 and dense, PostgreSQL with pgvector on
  DBOD). Index and embeddings are a rebuildable cache; Git is the source of truth.
- Original PDFs and scans: CERN storage (EOS, Open Data portal), referenced from sidecars.

### Model

- GLM-5.3-Flash as deployed by CERN: 1M context, tool calling, hybrid sparse and linear
  attention. Unverified here; check with the `probe-model-endpoint` skill before it goes
  to `docs/cern-infrastructure.md`.
- A large context means no tight-budget compaction, but: test exact-number recall at large
  context (needle tests on real DELPHI tables, 50K against 800K), and CERN prefix caching
  reportedly works poorly, so every turn re-prefills; keep the context lean.

### Own frontend (no Open WebUI)

- Needed: CERN SSO (OIDC proxy on PaaS), conversation persistence in PostgreSQL, a
  streaming UI with Markdown and LaTeX, visible tool calls, clickable citations.
- Not needed: Python execution, pipelines, an admin or model marketplace.
- Agent loop: PydanticAI. The tools are also exposed as an MCP server, reusable from
  Claude Code and others.

### Agent tools (keep the set small)

- `search(collection, query, filters)`, `read_wiki(path)`, `list_links(path)`,
  `fetch(chunk_id)`, `pin(chunk_id)`, optionally `inspire(query)`.
- The system prompt describes each collection: content, period, quality (for example
  "OCR noise").
- Strategy: vector search for an entry point, then browse wiki links, then read raw chunks.

### Context management (harness-driven, deterministic)

- Turn N: retrieve and answer with full chunks. Turn N+1: keep them (the user may object
  or ask for detail). Turn N+2: replace them with stubs: document id, page or table, chunk
  ids, plus the exact facts used (value, stat and syst, energy, period), extracted
  deterministically from the answer's citations and not from model summaries.
- Later objections: re-fetch the same chunk ids, do not re-run the search.
- Pinned chunks are never cleared.

### Licensing and copyright

- Sidecar field `rights` (the licence of the document, not of the program): `cc-by`, `cc0`, `publisher` or `unknown`.
- Journal papers: full text only in the private repository and index; RAG use under the
  EU text-and-data-mining exception (section 42h UrhG, DSM Directive Art. 3 for research
  organisations); no public redistribution.
- DELPHI Notes: released under CC0 by the DELPHI data preservation, re-use, and open
  access policy (12 March 2024, endorsed by the collaboration board, DOI
  10.7483/OPENDATA.DELPHI.0X8O.FBUH), section 3: "Various internal DELPHI notes and
  manuals, that are required for the understanding of data are also released under the
  terms of the CC0 waiver" on CDS. It covers notes and manuals, not publications, theses
  or talks; whether "various" means every note on CDS is a question for the DELPHI data
  preservation board. It asks for credit to the collaboration. Private Notes are excluded.
- Theses: per-item or author consent.
- Own wiki text (the cards and the pages generated from them): CC0 (decided 2026-12-20,
  changed from CC-BY 4.0), in line with the DELPHI policy and CERN's convention for
  metadata. Credit is requested, not required.
- Output guard in code, not only in the prompt: n-gram overlap between answer and source
  chunks; truncate or replace verbatim runs above about 20 to 25 words from non-open
  sources. The prompt also says: paraphrase, quote restricted sources only briefly with
  citation and DOI link.
- Attribution for `cc-by` sources (2026-11-29). CC-BY requires naming the rights holder,
  the source and the licence, and marking changes, whenever text is reproduced or
  adapted; `cc0` requires nothing. A pointer (document id, pages, title, link) is no use
  of the text, and facts and numbers in the agent's own words are not protected, so
  neither needs attribution under the licence. Rule: the output guard, which already
  measures verbatim overlap per source, adds an attribution line next to the citation
  (for example "© CERN, CC BY 4.0") when the overlap with a `cc-by` source passes a
  threshold. Simpler alternative: add the line to every citation of a `cc-by` source,
  which is always correct. The public site puts the line on every full page of a `cc-by`
  document. General reading of the licence, not legal advice; the DELPHI or CERN side
  may prefer one variant.
- Offering a whole converted document (2026-11-29). Converting a PDF to Markdown copies
  and changes the text, so offering the Markdown file is sharing the work. `cc0`: allowed,
  nothing required, a pointer to the original still recommended. `cc-by`: allowed with
  rights holder, title, link to the original, licence with link, and a note of the
  changes. `publisher` and `unknown`: not offered publicly; only snippets and pointers.
  Every offered file starts with a header block, so the information travels with a
  download, for example: "Source: CDS record 2629254, https://cds.cern.ch/record/2629254
  (PDF). © CERN, CC BY 4.0. Converted from PDF to Markdown by AMALDI (Docling, OCR and
  symbol corrections); may contain conversion errors. The PDF is authoritative." The core
  returns stored text unchanged; the agent, the chat UI and the public site add the
  block, and so does the knowledge-base repository if it publishes the files.
- Access by rights (decided 2026-12-20). Every document is indexed and searchable,
  whatever its `rights`. What differs is who sees the text:
  - Our agent (`pg-retrieve-agent`) reads every document in full and answers in its own
    words; its output guard limits verbatim runs from `publisher` and `unknown` sources
    and adds attribution for `cc-by`.
  - Humans in the UI browse the converted Markdown of `cc0` and `cc-by` documents only.
    For `publisher` and `unknown` they get the metadata, snippets and links.
  - Every document, open or not, offers a link to the original at its source: the CDS
    record, arXiv (with version) or the DOI. The UI never serves our own copy of a
    restricted PDF, which would be redistribution like the Markdown.
  - A published paper offers both: the preprint to read (arXiv or CDS, as a link) and the
    DOI link to the publisher's version. The UI says which version the text is, from
    `text_version`, which the catalogue step still has to record.
  - Outside agents over MCP get what humans get: full text only of `cc0` and `cc-by`
    documents (section 5, open point 3, now settled).
- Papers available only as publisher PDFs (2026-12-20). Some papers have no open preprint;
  the only text is the journal PDF, readable at CERN through the library's subscriptions.
  They are `publisher`, not `unknown`: the copyright is known. Handling is the same as
  for `unknown`: indexed and read by our agent, never offered as text. The basis is not
  US-style "fair use", which European law does not have, but the text-and-data-mining
  exceptions for scientific research (EU DSM Directive Art. 3, Austrian UrhG section 42h,
  Swiss URG Art. 24d since 2020), which allow copies for analysis with lawful access but
  not making the works available, plus the right of quotation for short cited passages.
  Open points: whether CERN's subscription licences (or MBI's) restrict text and data
  mining or use with AI tools, and whose lawful access counts when the service runs at
  CERN but answers eduGAIN users elsewhere. Ask the CERN library before such papers are
  loaded for the public site. General reading, not legal advice.
- Publisher terms for text and data mining (read 2026-12-20 on the publishers' own pages;
  none shows a date or version except where noted). They bind content obtained under the
  publisher's licence, for example a journal PDF fetched with a subscription; a CERN
  preprint from CDS takes its rights from the CDS record instead. In the EU, a contract
  term that conflicts with the research exception (DSM Directive Art. 3) is unenforceable
  (Art. 7(1)), and a publisher's machine-readable "TDM reservation" is the opt-out of
  Art. 4, which does not touch Art. 3. CERN is in Switzerland, where the EU rules do not
  apply; whether URG Art. 24d yields to contract terms is not known.
  - Elsevier (Phys. Lett. B, Nucl. Instrum. Meth., Phys. Rep.): subscribers may text-mine
    for non-commercial research through a personal API key and a click-through licence.
    Outputs: snippets of at most 200 characters per article, each with a DOI link back,
    no commercial use. Not allowed under the licence: sharing the corpus ("personal to
    you"), substantially retaining or redistributing it, derivative works of it. AI, LLMs
    and retrieval are not mentioned.
  - APS (Physical Review): no text-mining route for articles, only research datasets of
    metadata and citations on request. The terms of use (December 2017) forbid
    systematic download without written permission; quoting excerpts needs permission.
    No AI clause. Accepted manuscripts may go on arXiv, but not under a Creative Commons
    licence, so they are `publisher` there too.
  - Springer Nature (Z. Phys. C, Eur. Phys. J. C, JHEP, Nature): text mining of
    subscribed content is included in institutional subscriptions for non-commercial
    research, with copies on an internal server for the duration of a project and no
    access for third parties. Its TDM reservation policy "explicitly reserves all rights
    in the Content for any kind of text-and-data-mining" and for any "development,
    training, programming, improving or enriching" of AI systems; inquiries go to
    datasolutions@springernature.com. Open-access content follows its licence.
  - SCOAP3 makes many HEP articles CC BY since 2014 (among them Phys. Lett. B, Eur. Phys.
    J. C and JHEP, and some Physical Review articles later); which journals and years,
    to verify on the SCOAP3 site. Almost all DELPHI papers predate it.
  - Practice for AMALDI: convert and cite the open version wherever one exists (CERN
    preprints, arXiv, SCOAP3). For papers with only a publisher text: `publisher`, read by
    our agent under the statutory research exception, never shown as text, outputs at
    most 200 characters of verbatim text per article (Elsevier's limit, used for every
    publisher) with a DOI link. Ask the CERN library about its agreements with these
    publishers before such papers reach the public site. General reading of public
    pages, not legal advice.
- Preprints and published versions (2026-11-29). Many DELPHI papers exist as a CERN
  preprint (CERN-PPE, CERN-EP), often on arXiv, and as a journal article. The pointer
  always names the version of record (journal reference and DOI) and says which version
  the text is (for example "text of preprint CERN-EP/2000-012; published in Eur. Phys.
  J. C 18 (2000) 203, DOI ..."). Rights follow the version the text comes from, not the
  journal version:
  - CERN preprints: checked on six DELPHI publication records on CDS (2026-11-29). The
    records from 1983 to 1999 (CERN-EP-INT, CERN-PPE, CERN-OPEN numbers; Phys. Lett. B
    and Z. Phys. C articles) carry no licence and no copyright statement. The 2003
    record (CERN-EP-2003-015, Phys. Lett. B 565) says CC-BY-3.0 with "Published by
    Elsevier B.V.". So there is no general rule for CERN preprints: the licence comes
    from each record (MARC 540), and a record without one stays `unknown`. A CDS record
    can hold both the preprint and the published file; which file the corpus copy is
    decides which statement applies.
  - Journal versions: publisher copyright, unless the article is open access under a
    licence (for example SCOAP3 articles under CC BY); the INSPIRE or publisher record
    says which.
  - arXiv versions: the licence is chosen per submission and recorded on the arXiv
    record. The default arXiv licence only allows arXiv to distribute the paper, so it
    counts as `publisher` for reuse; CC BY and CC0 submissions map to `cc-by` and `cc0`,
    the CC BY-NC and BY-SA variants to `unknown` until a policy for them exists. The
    pointer names the arXiv id with its version (for example `hep-ex/0003002v1`).
  Which version each corpus document is (the `source.pdf` names `__cds`, so mostly the
  CDS copy) must be recorded by the catalogue step, so the rule can tell them apart.
- Which version to convert (2026-11-29): the version of record when it is open access,
  otherwise the preprint.
  - Open access means an open licence on the article (for example CC BY), as stated by
    the INSPIRE record, the CDS record or the publisher. Free to read under a publisher's
    own user licence (such as an open archive) does not count.
  - Values can change in refereeing. A citation from a preprint text says "preprint;
    values may differ from the published version" next to the pointer to the version of
    record. Cards extracted from a preprint carry the preprint's values, and HEPData
    usually holds the published ones, so a mismatch in the HEPData comparison may be a
    version difference rather than an extraction error.
  - The rule picks the better text, not an open one: the CERN preprints checked from
    1983 to 1999 state no licence, so their `rights` stays `unknown`.
  - The choice is made upstream, in the knowledge-base repository's catalogue and
    conversion step, which records per document the version of the text (`preprint` or
    `published`), the licence of that version, and the journal reference and DOI of the
    version of record. `pg-retrieve-delphi` passes them through. Switching a paper to
    its published version changes the text, so the service replaces and re-embeds it.

### Public Quartz site (GitLab Pages CI)

- Built from a filtered subset only. Open-licensed sources get a full page; restricted
  sources get a generated stub page (not a redirect, to keep backlinks and the graph):
  title, authors, year, journal, report number, links (DOI, arXiv, CDS, INSPIRE), own
  summary and key results with provenance, backlinks, and the abstract from arXiv
  metadata (CC0).

### Evaluation idea

- MBI AI Physics Bench: multi-hop DELPHI questions; compare full context, lag-by-one
  clearing and pointer re-fetch at different context sizes.

## 3. Open points for this repository

1. The licence values and TDM argument constrain the "only the configured model endpoint"
   rule only if text leaves CERN; the gateway is on-premises, so they do not change it.
   Confirm with the Data Preservation Board when the licence field is filled.
2. Where the AMALDI application lives (frontend, agent loop, Quartz build): probably a
   separate repository next to `pg-retrieve-delphi`. Not decided.
3. Whether the agent's `pin` and stub facts need a stable fact id from the core or from
   pg-retrieve-wiki elements (`result` with a key); not needed for a first version.

## 4. Tracing the agent loop (decided 2026-11-29)

The rules are in the agent's specification, section 12; this is the detail behind them.

The core's rules apply (spec 15): OpenTelemetry with the GenAI conventions, ids and
numbers by default, content only with capture switched on and only to an on-premises
collector. The agent and the evaluation are the main users of these traces, because the
interesting decisions happen in the loop.

**One turn, one trace.** A request to the agent's Responses API is a trace; the
conversation id (`gen_ai.conversation.id`) links the turns of a conversation, since a
conversation can last days. The trace id comes back with the response, so the
evaluation and the chat UI can show or record it.

| Span or event | Attributes (ids and numbers) |
|---|---|
| `invoke_agent` (the turn) | conversation id, turn number, principal id, deployment, model, tools offered, loop steps, total tokens, stop reason |
| `chat <model>` per model call | `gen_ai.*` model and usage, context size in tokens per part (system, history, stubs, pinned, fresh tool results), finish reason |
| `execute_tool <name>` per tool call | `gen_ai.tool.name`, `gen_ai.tool.call.id`, argument sizes, for `search` the collections, filters (names, not values) and the returned `chunk_id`s, result size, error; the core's spans nest under it |
| event `context.stubbed` | turn age, chunk ids replaced, facts kept, tokens before and after |
| event `context.refetched` | chunk ids re-read instead of a new search |
| event `context.pinned`, `context.unpinned` | chunk ids |
| event `context.truncated` | which tool result, characters dropped, the limit that applied |
| event `context.compacted` (if ever used) | turns summarised, tokens before and after |
| event `guard.redacted` | rule, longest verbatim run in words, characters removed, `chunk_id` and `rights` of the source |

- **Deterministic context rules make good traces.** Because stubbing follows fixed rules
  (section 2, "Context management"), each event records the rule and its inputs, so a
  wrong answer can be replayed: what the model saw at each step is reconstructable from
  the chunk ids, the stubs and the core's stable ids, without storing the text.
- **Content.** With capture on, `chat` spans carry the messages as GenAI events and
  `execute_tool` spans the tool arguments and results. Off by default, as in the core.
- **Evaluation.** The Responses API already returns tool calls and their results as
  typed output items; the evaluation reads the loop from there and keeps the trace id
  for looking deeper. Traces are for diagnosis, not the evaluation's data source.

## 5. Audience and access (decided 2026-12-15)

AMALDI will be open to everyone with an eduGAIN account, signing in through CERN SSO, and
reachable from outside CERN. eduGAIN joins thousands of universities and research
institutes, so the audience is close to any academic, not the DELPHI collaboration. A
sign-in says who someone is, not that they are entitled to a document.

- **The chat UI and the MCP server face the Internet.** Users outside CERN can also connect
  their own agents to the core's MCP server. The agent's API and the rest of the core's
  HTTP API (ingest, indexes, grants) stay reachable from CERN networks only. On PaaS a
  route's visibility is set per route, and a route can be limited to a path, so `/mcp`
  gets a public route of its own. Not tried yet.
- **No anonymous use**, as in the core (spec 1.2).
- **The PaaS trial is not affected.** It stays limited to CERN, with pg-retrieve's own
  tokens and test documents.

**One host name, one path per service (decided 2026-12-23).** The deployment has a single
name, `delphi-amaldi.app.cern.ch`, instead of one per service. Each path is an OpenShift
route of its own, with its own visibility:

| Path | Service | Reachable from |
|---|---|---|
| `/` | `pg-retrieve-chat` | everywhere, with sign-in |
| `/mcp` | the core's MCP server | everywhere, with sign-in |
| `/agent/v1/...` | `pg-retrieve-agent`, the OpenAI-compatible API | CERN only |
| `/api/v1/...` | the core's HTTP API | CERN only |

- **Personal tokens are part of the chat UI** (decided 2026-12-23). The core has no page of
  its own. The chat's server lists, creates and revokes them through the core's
  `/me/tokens` with the user's OIDC token, inside the project, so no part of `/api` has
  to be public for that.
- **Testing without sign-in.** The chat can take one fixed core token from the environment
  (`PG_RETRIEVE_TOKEN`) and use it for every request. It is an explicit test mode: the
  chat refuses to start with both a fixed token and sign-in configured, and such a
  deployment is never reachable from outside CERN, since every visitor acts with that
  token's rights. The token is restricted to `read` on the test collections.
- An OpenAI client uses `https://delphi-amaldi.app.cern.ch/agent/v1` as its base URL. The
  chat's server calls the agent, and the agent the core, inside the project, so neither
  needs a public route for that.
- `/api` is the core's `server.path_prefix` and `/v1` its API version (spec 11.1). The
  agent needs the same kind of setting.
- All paths share one origin, so no CORS setup is needed, but a script injected into the
  chat page could call the APIs as the signed-in user. The chat must sanitise the
  Markdown it displays and must not leave tokens where page scripts can read them.
- MBI has a name of its own: other users, sign-in and data.
- In use on the trial since 2026-12-26 for `/api` and `/mcp`, both limited to CERN; the old
  name `search-delphi-amaldi.app.cern.ch` was removed on 2026-12-31.

Open before AMALDI is opened:

1. **`read` for every signed-in user.** A new user sees no collection until a grant
   reaches them or a group of theirs, and the core has no group of all signed-in users.
   First option: a role that the CERN application portal gives to every eduGAIN account,
   read from `cern_roles` by the `claim` group source (spec 1.4) and granted `read`; no
   code change. Otherwise a built-in group per issuer in the core, spec first. To check:
   that CERN SSO admits eduGAIN accounts to an application, at which assurance level, and
   that `cern_upn` is present and unique for them.
2. **Document rights in the chat.** Texts marked `publisher` or `unknown` are shown only as
   snippets and pointers (section 2, "Licensing and copyright"), so the output guard must
   work before the opening, not after it. It must cover everything the UI can show,
   including tool results and source views, not only the answer. Many documents are still
   `unknown`. To confirm with the Data Preservation Board: that answering this audience
   from restricted texts is covered by the text-and-data-mining argument.
3. **Document rights over MCP** (settled 2026-12-20). The output guard does not help here:
   the core returns stored text in full (`get_document`, `get_chunk`, resources) and does
   not interpret `rights`. Two ways were considered: separate collections by rights
   (no core change, but the chat, which passes the user's token on, could then not
   answer from restricted texts either), or a rule in the core. Decided: a rule in the
   core that depends on the caller. A token carries a property that allows the full text
   of restricted documents; our agent's service token has it, personal tokens of users
   and outside agents do not. Without it, the reading tools return metadata and snippets
   for documents whose `rights` are not open (`cc0`, `cc-by`). The open values and the
   field name come from configuration or the profile, so the core still knows no
   licence. This moves a piece of licensing into the core, against its present scope
   (CLAUDE.md): spec first (`docs/spec.md` sections 1 and 4). To settle there: the chat
   passes the user's token on, so that collection rights stay the user's, yet only the
   agent may read restricted text in full. The request must carry both, for example the
   agent's service token acting on behalf of the user, with the user's collections and
   the agent's full-text property. Specified in `docs/spec.md` 1.13 (2026-12-20): the
   chat passes the user's token on, the agent adds its `full_text` token in a second
   header, and documents without an open rights value count as restricted.
4. **Sign-in for MCP clients.** They need a bearer token. Today that is a personal token
   made in the chat UI (decided 2026-12-23). To check: what the common MCP clients accept for remote
   servers, and whether OAuth for MCP is worth adding.
5. **Limits per user.** Every question costs several calls to the shared AI gateway, and an
   MCP search at least one for the query's embedding. Needed: a limit per user and a total
   for the deployment, in `pg-retrieve-agent` for the chat and in the core for MCP, where
   a limit per principal is specified (spec 4.7) but not implemented. To ask the gateway team: whether a service may use it on behalf of
   users outside CERN, and which quota a dedicated team gets.
