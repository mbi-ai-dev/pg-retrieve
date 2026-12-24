# Documentation and repository plan

Planning brief, recorded 2026-12-05. Not a spec: decisions marked "open" are to be asked
before acting. The section "Checked against the repository" at the end lists where the
brief and the repositories disagree; resolve those first.

## 1. Goal

Write a human user manual for pg-retrieve (hybrid search over documents, with a FastAPI
HTTP API, an MCP server, an agent layer and a web UI). Structure it after Diataxis
(diataxis.fr). Reference material is generated from code, everything else is
hand-written. Work in small steps and ask before making decisions that are marked
"open" below.

## 2. Repositories

The repo names below were given informally. Confirm the exact spellings against the
real remotes before using them in URLs or config.

| Repo | Role | Docs it owns |
|---|---|---|
| `pg-retrieve` | Core: hybrid search, FastAPI HTTP API, MCP server, CLI | Generated reference (REST, MCP tools, Python API, CLI) |
| `pg-retrieve-agent` | Agent layer on top of the core | Reference for its API and config |
| `pg-retrieve-chat` | Web UI (chat) on top of `pg-retrieve-agent` | UI user guide; contract with the agent's API |
| `pg-retrieve-delphi` | Deployment for the DELPHI/LEP use case | Corpus, taxonomy, ingestion setup, example queries. Private |
| `pg-retrieve-mbi` | Deployment for the institute (MBI) | Same, for institute content and users. Private |
| `pg-retrieve-paper` | The publication about the system | None in the manual. Private |

The first three are the product. `-delphi` and `-mbi` are deployments (instances) of
the product. `-paper` is neither: it is not part of the manual and the public site
never links to it. The evaluation stays in its own repository, separate from `-paper`
(decided 2026-12-06).

Decided (2026-12-06): the web UI is `pg-retrieve-chat`; `pg-retrieve-web` keeps its
CLAUDE.md meaning (website ingestion source package). `pg-retrieve-agent` is used
mainly as the backend of `pg-retrieve-chat` and by the evaluation, through its API.
Other users who connect their own agents use the core's MCP server, not the agent
repo. So the agent needs a reference page, not a tutorial; the MCP how-to in the core
manual is the entry point for agent users.

## 3. Technology facts

- API: plain FastAPI (`fastapi>=0.115`), served by Uvicorn. Endpoints include
  `/search`, `/me`, `/ui/*` and the reading endpoints.
- MCP: the official MCP Python SDK, package `mcp>=2.3`, using `MCPServer`
  (`from mcp.server import MCPServer`). `MCPServer` replaced `FastMCP` inside the SDK
  from mcp 2 onwards, and modules under `mcp.server.fastmcp.*` now live under
  `mcp.server.mcpserver.*`. Do NOT use the third-party "FastMCP 2" package. CLAUDE.md
  sets that rule.
- Docstrings: Google style, consistently, in all repos.

## 4. Documentation generator

Decision: **Zensical** (successor to Material for MkDocs, same team; reads
`mkdocs.yml`; Python-Markdown dialect).

Reasoning:

- Material for MkDocs is in maintenance mode, with fixes promised only until
  5 Nov 2026. MkDocs 2.0 is a breaking rewrite. Do not start a new site on either.
- Sphinx + MyST + Napoleon is the alternative. It is stronger for a large Python API
  reference, PDF/ePub/man-page output and intersphinx, but none of these is a
  requirement here.
- Zensical is young (0.0.x). Mitigate this by writing plain, portable Markdown,
  avoiding exotic extensions, and building in CI.
- Check against the Zensical docs which plugins are supported before relying on them.
  Unsupported MkDocs plugin config is silently ignored. Known as supported in its
  compatibility list: mkdocstrings (via `mkdocstrings-python`), `api-autonav`,
  `autoapi`, a mike fork for versioning, minify, section-index. mkdocstrings
  backlinks are not supported.
- Napoleon is Sphinx-only; with mkdocstrings the docstring style is set with
  `docstring_style`.
- Fallback if Zensical becomes a problem: switch to Sphinx + MyST + Furo. Content stays
  in Markdown, so migration is mostly configuration.

## 5. Structure of the manual (one Diataxis type per page)

Central docs repo `pg-retrieve-docs`:

```
docs/
  index.md              what each repo does; links to the right section
  tutorials/            first success: install, load a corpus, first query
                        (CLI, API, MCP)
  how-to/               task recipes: filter, re-index, use from the web UI,
                        use from Claude via MCP, use the agent, deploy
  reference/            cli.md, python-api.md, rest-api.md, mcp-tools.md
                        (generated, see section 6)
  explanation/          hybrid search design, scores, limits, security model,
                        compatibility table
```

Rules:

- Each page is exactly one type: tutorial, how-to, reference or explanation.
- Behaviour shared by the REST API and the MCP search tool is explained once in an
  explanation page. Both references link to it.
- Deployment repos (`-delphi`, `-mbi`) keep short manuals of their own, link to the
  central manual for anything generic, and document only what is specific (data
  sources, taxonomy, config, users, operations). Never duplicate generic material
  there.
- Public site must not depend on private repos at build time.

Hand-written content to include:

- Quickstart with a real command and real output.
- Authentication and `/me` semantics, `/search` filters and pagination, error format,
  rate limits if any.
- MCP: client setup (Claude Desktop, Claude Code), transport, env vars, when to use
  each tool and in what order, example prompts, security notes (what data is exposed,
  whether anything can write).
- Compatibility table: which versions of `-agent`, `-chat` and the deployments work
  with which `pg-retrieve` version. Record the tested `mcp` and `fastapi` versions.

## 6. Generated reference (scripts in each owning repo, run in CI)

1. `scripts/dump_openapi.py` in `pg-retrieve`
   - Import the FastAPI app, write `app.openapi()` to `docs/reference/openapi.json`
     (no Uvicorn needed).
   - Render with a static ReDoc or Swagger page linked from `rest-api.md` (the safe
     choice, since no OpenAPI plugin is confirmed for Zensical).
   - Document `/search`, `/me` and the reading endpoints as the supported API. Exclude
     `/ui/*` from the public schema (`include_in_schema=False`) or tag it "internal,
     unstable".
2. `scripts/dump_mcp_tools.py` in `pg-retrieve`
   - Connect the SDK's in-memory `Client` to the `MCPServer` instance and call
     `list_tools()`. NOT VERIFIED: check the exact method names against the "Testing"
     page of the MCP Python SDK v2 docs. Fall back to the MCP Inspector CLI if
     awkward.
   - Write one Markdown section per tool: name, description, parameters (type,
     required, default), output shape, one example call.
3. API reference of Python modules via mkdocstrings-python.
4. CI in every code repo regenerates its reference and publishes it as a build
   artifact. The docs repo's CI pulls the artifacts and builds the site. CI fails if
   committed generated output differs from regenerated output. A change to a code
   repo's API should trigger a docs rebuild.

## 7. Code changes needed in the repos

- FastAPI: add `summary`, `description`, `response_model`, `responses` and `tags` to
  every route; add `Field(description=..., examples=[...])` to Pydantic models. This
  text becomes the reference.
- MCP: write precise tool descriptions. Models and humans both read them.
- Docstrings: Google style on all public functions and classes.
- Treat the OpenAPI schema as the contract between `pg-retrieve` and
  `pg-retrieve-agent`, and the agent's API as the contract with `pg-retrieve-chat`;
  a schema change should fail CI in the consuming repo.
- Each repo gets a `CLAUDE.md` saying where its docs live and which script regenerates
  its reference.

## 8. GitHub organisation (institute level)

Context: the institute is the Marietta Blau Institute for Particle Physics (MBI) of
the Austrian Academy of Sciences (OeAW). There is no institute policy on open-source
release, so these decisions are made and recorded by the project itself. The project
does not wait for the organisation to start the documentation work, because moving
later only changes URLs.

Decided (2026-12-05): the organisation is **`mbi-ai-dev`**, a new one rather than
`HephyAnalysisSW`. The project owns the domain `mbi-ai.dev`; GitHub names cannot contain
dots, so the organisation spells it with a hyphen and verifies the domain instead. Having
MBI in the name is wanted. The director's approval is not needed for it. Names checked on
2026-12-05: `mbi` and `mbi-ai` are taken by personal accounts; `mbi-ai-dev` and
`pg-retrieve` were free.

Consequences:

- Container image: `ghcr.io/mbi-ai-dev/pg-retrieve`. `release.yml` derives the owner
  from the repository, so only the `org.opencontainers.image.source` label in
  `Containerfile` names the account. No image has been pushed yet; moving before the
  first release means the path never changes for users.
- Docs site: GitHub Pages for `pg-retrieve-docs` with a custom domain under
  `mbi-ai.dev` (for example `docs.mbi-ai.dev`).
- Optional: an empty `pg-retrieve` organisation holding the project name.

Moves (GitHub "Transfer ownership", which redirects old URLs). Done 2026-12-05; the domain
`mbi-ai.dev` is verified on the organisation:

| Repository | Visibility | Changes after the transfer |
| --- | --- | --- |
| `pg-retrieve` | public | `Containerfile` source label, local remote |
| `pg-retrieve-delphi` | private | local remote (no account names in the repo) |
| `pg-retrieve-mbi` | private | local remote (no account names in the repo) |

`pg-retrieve-agent`, `-chat`, `-web`, `-wiki`, `-docs` and `-paper` are created in the
organisation directly. Other DELPHI repositories (`delphi-nanoaod`, ...) are not part
of this move.

Setup checklist:

1. (Dropped 2026-12-05: no written OK from the director is needed.)
2. Verify `mbi-ai.dev` on the organisation (DNS TXT record).
3. Create the organisation with at least two owners (one an institutional role), 2FA
   required, institutional email.
4. Create the `.github` repo with contributing guide, issue templates, profile README
   and a short `GOVERNANCE.md` (who maintains, how contributions are accepted, who may
   become an owner).
5. Licence: MIT or Apache 2.0 for the product repos. Add `LICENSE` and a
   `CITATION.cff` to each. Check whether any funder (for example FWF) expects
   open-source release or acknowledgement text.
6. Visibility: public for `pg-retrieve`, `-agent`, `-chat`, `-docs`. Keep
   `pg-retrieve-mbi` private (or on institute infrastructure) and `pg-retrieve-paper`
   private. Check the licence of
   the corpus before publishing anything in `pg-retrieve-delphi`. Never commit
   credentials, hostnames or internal documents to a public repo.
7. Transfer existing repos with GitHub's "Transfer ownership" (keeps issues and
   history and redirects the old URL). Do not recreate a repo under an old name
   afterwards. Update remotes, `pyproject.toml`, docs and CI URLs.
8. Publish the docs from `pg-retrieve-docs` with GitHub Pages.

## 8b. Definition of done for the first milestone

- `pg-retrieve-docs` builds with Zensical with no broken links.
- Quickstart commands run exactly as written.
- `openapi.json` and the MCP tool reference are generated by CI and match the code.
- The compatibility table exists, with tested versions of `mcp` and `fastapi`.
- Each repo has a `CLAUDE.md` pointing to its docs and regeneration scripts.

## 9. Suggested order of work

1. Add docstrings, route metadata and tool descriptions in `pg-retrieve`.
2. Write the two generation scripts and the CI steps.
3. Set up `pg-retrieve-docs` with the Zensical config and the Diataxis skeleton.
4. Write the quickstart tutorial, then the explanation pages for search and scoring,
   then the how-tos.
5. Add the other product repos' references and the deployment manuals.
6. Create the organisation `mbi-ai-dev` and transfer the repos, preferably before the
   first release of `pg-retrieve`.

## Checked against the repository (2026-12-05)

Facts found when the brief was recorded; nothing was changed because of them.

1. **Repository names conflict with CLAUDE.md.** The brief calls the web UI
   `pg-retrieve-web`. CLAUDE.md uses `pg-retrieve-web` for the *website ingestion*
   source package (websites to Markdown) and `pg-retrieve-chat` for the chat UI on
   top of `pg-retrieve-agent`. Resolved 2026-12-06: the web UI is `pg-retrieve-chat`
   (section 2).
2. **Remotes.** `pg-retrieve` is public (moved to `mbi-ai-dev` on 2026-12-05); `pg-retrieve-delphi` and
   `pg-retrieve-mbi` exist and are private; `pg-retrieve-agent` is public (2026-12-24). `pg-retrieve-web`,
   `pg-retrieve-chat`, `pg-retrieve-docs` and `pg-retrieve-paper` do not exist yet.
3. **`/ui/*` lives in the core.** The core serves its own `/ui/me` page and
   `/ui/config` (spec 1.12) for sign-in and personal tokens; the brief assigns `/ui/*`
   to the web UI's contract; with the UI in `pg-retrieve-chat`, its contract is the
   agent's API instead. Excluding `/ui/*` from the public OpenAPI schema (section
   6) fits either way.
4. **Licence.** `pg-retrieve` is already Apache 2.0, with `NOTICE` naming the Austrian
   Academy of Sciences as copyright holder. There is no `CITATION.cff` yet.
5. **Docstrings.** No module in `src/pg_retrieve` uses Google-style `Args:` or
   `Returns:` sections today; the code has one-line docstrings that cite spec
   sections. Section 7's docstring work is therefore new work, and `ruff`'s
   pydocstyle rules (`D`, `convention = "google"`) could enforce it.
6. **Organisation.** `HephyAnalysisSW` exists on GitHub (50 public repositories).
   Not reused: `mbi-ai-dev` was chosen on 2026-12-05 (section 8).
7. **MCP facts** in section 3 agree with CLAUDE.md's stack (official SDK, `MCPServer`,
   not FastMCP 2).
