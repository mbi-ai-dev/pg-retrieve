# CERN infrastructure for pg-retrieve

Verified facts about the reference deployment. Everything here is configuration input,
not design input: the service must also run outside CERN. Each section carries the date
it was last checked. Re-check before relying on a version number.

## DBOD PostgreSQL (checked 2026-11-16)

Source: [DBOD extensions](https://dbod-user-guide.web.cern.ch/getting_started/PostgreSQL/extensions),
[configuration files](https://dbod-user-guide.web.cern.ch/instance_management/configuration_files/),
[versioning policy](https://dbod-user-guide.web.cern.ch/getting_started/PostgreSQL/versioning-policy/).

Extensions in the DBOD server package that matter here:

| Extension | Version | Use |
|---|---|---|
| `vector` (pgvector) | 0.7.0 listed | The guide's list is out of date: live instances have 0.8.0 (PG 15) and 0.8.2 (PG 17). |
| `pg_trgm` | 1.6 | Fuzzy matching, optional. |
| `unaccent` | present | Text search normalisation. |
| `btree_gin` | present | Composite metadata indexes. |
| `pg_cron` | present | Background jobs, if ever needed. |
| `pg_textsearch` | absent | Would need a SNOW ticket; see below. |

Other facts:

- Missing extensions: open a SNOW ticket to the DBOD service. The team evaluates the
  request and builds a new RPM. Security review applies.
- `postgresql.conf` is editable through the DBOD web file editor. `shared_buffers` is
  capped at 2 GB and `max_connections` at 150. Other changes need a ticket.
- A new PostgreSQL major is added each November, one year after upstream release, and
  supported for five years. PostgreSQL 17 is the current target.
- Check the live instance rather than this table: `SELECT * FROM pg_available_extensions`.
  The `check-postgres-target` skill does this.

### pg-retrieve instance (checked 2026-11-19)

`check-postgres-target` run as `admin` on `dbod-amaldidb.cern.ch:6605`, the instance
created for pg-retrieve.

- PostgreSQL 17.10. TLS on (connection used SSL). Password authentication; the
  temporary admin password was replaced on creation day.
- Available: `vector` **0.8.2**, so the iterative HNSW scan
  (`hnsw.iterative_scan`) exists for filtered vector queries. `pg_trgm` 1.6,
  `unaccent` 1.1, `btree_gin` 1.3, `pg_cron` 1.6, `pg_stat_statements` 1.11.
  76 extensions in total. Nothing beyond `plpgsql` installed yet.
- `pg_textsearch` not available. The tsvector backend is the default.
- Settings as on the older instance: `shared_buffers` 1 GB, `max_connections` 100,
  `work_mem` 4 MB, `maintenance_work_mem` 64 MB.
- `admin` has `CREATEDB` and `CREATEROLE`, is not superuser, and cannot create in the
  `postgres` database. Whether `admin` may `CREATE EXTENSION vector` in its own database
  is still to be confirmed by the first migration.

### Live check of an older instance (2026-11-19)

`check-postgres-target` run as `admin` against an older DBOD instance (not the
pg-retrieve one). Re-run on the PostgreSQL 17 instance before relying on it.

- PostgreSQL 15.15. Password authentication; psql first tries GSSAPI, which fails
  harmlessly (`gssencmode=disable` silences it).
- Available: `vector` **0.8.0** (newer than the 0.7.0 in the DBOD extension list, so the
  shipped version differs by package), `pg_trgm` 1.6, `unaccent` 1.1, `btree_gin` 1.3,
  `pg_cron` 1.6, `pg_stat_statements` 1.10. 69 extensions in total.
- `pg_textsearch` not available. The tsvector backend is the default.
- Text search configs: the 29 built-in ones, including `english`, `simple`, `german`,
  `french`, `italian`, `russian`.
- Settings: `shared_buffers` 1 GB, `max_connections` 100, `work_mem` 4 MB,
  `maintenance_work_mem` 64 MB (too small for a fast HNSW build over 150k vectors;
  raise it per session in the index build).
- `admin` is not superuser but has `CREATEDB` and `CREATEROLE`. It cannot create in the
  `postgres` database (owned by `postgres`), so pg-retrieve needs its own database
  created by `admin`.
- `admin` cannot read `shared_preload_libraries` (needs `pg_read_all_settings`).

### pg_textsearch (checked 2026-11-16)

Source: [timescale/pg_textsearch](https://github.com/timescale/pg_textsearch), v1.5.1,
PostgreSQL License, supports PostgreSQL 17 and 18.

- Requires `shared_preload_libraries = 'pg_textsearch'` and a server restart, then
  `CREATE EXTENSION pg_textsearch` per database.
- Index: `CREATE INDEX ... USING bm25(content) WITH (text_config='english')`.
  Query: `ORDER BY content <@> 'terms' LIMIT n`. Scores are negative; lower is better.
- Shared-memory budget `pg_textsearch.memory_limit` defaults to 2 GB. That is the whole
  DBOD `shared_buffers` cap, so it would need tuning down.
- Metadata filters combined with BM25 ordering are post-filters, not one index scan.
  Works well only when the filter is selective.

## AI gateway (checked 2026-11-16, models 2026-11-30)

Source: [getting started](https://ml.docs.cern.ch/aigw/gettingstarted/),
[models](https://ml.docs.cern.ch/aigw/models/).

- Base URL `https://aigw.cern.ch/`; both `/v1/embeddings` and `/embeddings` answer
  (checked 2026-12-02), so pg-retrieve's `base_url` is `https://aigw.cern.ch/v1`.
  `embeddinggemma-300m` returned 768-dimensional vectors with L2 norm 1.0, and `usage`
  gives only the total `prompt_tokens` of a request, nothing per input, so truncation
  of a single input cannot be seen.
- Bearer API key from
  <https://aigw.cern.ch/ui/?page=api-keys>. Pick a team, then "All Team Models".
- OpenAI-compatible routes: `/v1/models`, `/embeddings`, `/chat/completions`,
  `/audio/transcriptions`. No rerank route.
- Default team is `sandbox` with limited quotas and the default model set. A dedicated
  team is requested through the SNOW form "ll-gateway-new-team". No rate limits or
  prices are published. Usage dashboard: <https://aigw.cern.ch/ui/usage/>.
- Data handling is not stated on the page. Only on-premises models may be used for the
  corpus. The two external Vertex AI preview models retired on 2026-11-20 and are no
  longer listed (2026-11-30).

Models on 2026-11-30, from the [models page](https://ml.docs.cern.ch/aigw/models/) and
`GET /v1/models` with our key. All are on-premises. The page gives the total
context; `/v1/models` splits it into input and output limits. Embedding dimensions are
measured with the `probe-model-endpoint` skill.

| Model id | Type | Context (input + output) | Notes |
|---|---|---|---|
| `qwen3.8-27b-fp16` | chat, vision | 131,072 (98,304 + 32,768) | reasoning off by default; logprob rerank works but is slower than the two candidates below; probe: 2.1 s for a one-token score |
| `qwen3.8-flash-next-int4` | chat, vision, MoE | 262,144 (196,608 + 65,536) | new; INT4; second rerank candidate; reasoning on by default (`xhigh`), off with `chat_template_kwargs: {"enable_thinking": false}` |
| `hf-qwen3-32b-awq` | chat | 16,384 (12,288 + 4,096) | |
| `gpt-oss-20b` | chat, reasoning | 32,768 (24,576 + 8,192) | effort low/medium/high, default medium |
| `gemma-4-12b-it-qat-w4a16-ct` | chat, multimodal | 131,072 (98,304 + 32,768) | INT4; first rerank candidate (`top_logprobs`, fastest); query-expansion candidate |
| `glm-5.3-flash-int4` | chat, vision, MoE | 1,048,576 (917,504 + 131,072) | INT4; reasoning high by default |
| `embeddinggemma-300m` | embedding | 2,048 | **768 dimensions** (measured); 0.9 s for one sentence |
| `e5-large-v2` | embedding | 512 | 1024 dimensions (measured, as documented) |
| `d3` | decision | 262,144 input | new; "answers yes/no, choice and score questions about a text, with a probability for each answer", text only, through `/v1/systemone` (not OpenAI-compatible); `/v1/models` gives its mode as `evaluation`. A rerank candidate to evaluate next to logprob scoring |
| `qwen3-asr-1.7b` | speech to text | 32,768 | not relevant |

**`top_logprobs` for yes/no rerank scoring (checked 2026-11-30).** One fixed harmless
prompt ("does the passage answer the query? yes or no"), `max_tokens: 1`,
`temperature: 0`, `logprobs: true`, `top_logprobs: 5`,
`chat_template_kwargs: {"enable_thinking": false}`, one relevant and one irrelevant
passage:

| Model | Logprobs | Relevant: top tokens | Irrelevant: top tokens | Latency |
|---|---|---|---|---|
| `gemma-4-12b-it-qat-w4a16-ct` | yes | `Yes` −0.005, `yes` −5.3 | `no` −0.16, `No` −1.9 | 0.1–0.3 s |
| `hf-qwen3-32b-awq` | yes | `yes` −0.65, `Yes` −0.74 | `No` −0.23, `no` −1.6 | 0.2–0.9 s |
| `qwen3.8-27b-fp16` | yes | `yes` −0.28, `Yes` −1.4, `No` −7.8 | `No` −0.26, `no` −1.5, `Yes` −6.3 | 0.1–2.8 s |
| `qwen3.8-flash-next-int4` | yes | `yes` −0.07, `Yes` −2.7 | `no` −0.03, `No` −3.7 | 0.4–1.1 s |
| `gpt-oss-20b` | unusable | first token `<\|channel\|>` (harmony format) | | 5.5 s |
| `glm-5.3-flash-int4` | unusable | first token `</think>` (−0.17); thinking flag ignored | | 0.3 s |

- The gateway returns `top_logprobs` for the Gemma and Qwen models, so the `llm` rerank
  backend can score with probabilities; no numeric fallback is needed for them.
- The answer comes in several spellings (`yes`, `Yes`, ` yes`), with the mass often
  split between them, so they must be summed (spec 13.8). The opposite answer is often
  outside the top 5; it then counts as 0.
- `gemma-4-12b-it-qat-w4a16-ct` is the fastest and the most decisive on this pair; it
  is the first candidate, with `qwen3.8-flash-next-int4` second. Ranking quality is for
  the evaluation repository.
- Latencies are single calls from lxplus; the first call to a model is slower.

Generally available models get six months of deprecation notice, preview models about
two weeks. Store the model name with every embedding set.

From the ML help desk meeting (recorded 2026-11-16): the serving options of the embedding
models (revision, precision, engine, truncation, pooling, normalisation) are not documented
and may differ from the models' public defaults. The gateway is heavily used, so prefer
small models for expansion and reranking. The Vertex AI models are not to be used. For
`embeddinggemma-300m` the gateway adds no task prefixes and serves the public pooling and
normalisation (measured 2026-12-15, "vLLM on a T4" below); the client adds them. The
compatibility check (`pg-retrieve embed-check`, spec 14.3) sends byte-identical inputs
to the gateway and to a self-hosted vLLM, so a server-side prefix makes it fail; run it
once a vLLM serves the same model.

**Embedding latency (measured 2026-12-31, from lxplus).** `embeddinggemma-300m`, made-up
text: queries of 6 words, chunks of 350 words. Other load on the gateway is unknown.

- Queries alone, one every 1.1 s, 50 in all: median 0.12 s, 90% under 0.25 s, but two
  took 3.3 and 4.4 s. The same query sent again after 1 s was answered in 0.13 and 0.27 s,
  and `GET /models` in under 0.05 s meanwhile, so single calls hang, not the gateway.
- Queries while chunks are embedded, phases of about 10 s with only 1 to 4 queries each, so
  an indication only:

| Indexing calls | Queries: median, longest | One indexing call | Chunks/s |
|---|---|---|---|
| 1 at a time, 1 chunk | 0.2 s, 8.8 s | 1.2 s | 0.4 |
| 4 at a time, 1 chunk | 5.6 s, 11.2 s | 1.7 s | 1.5 |
| 1 at a time, 8 chunks | 9.3 s, 9.3 s | 9.8 s | 0.8 |
| 4 at a time, 8 chunks | 1.0 s, 8.1 s | 10.8 s | 1.9 |

No call failed. The rate of about 2 chunks/s is what we got, not a documented limit.

With searches going before indexing (spec 14.3, 0.7.0, one queue worker configured), the
same day on the DELPHI service, whole searches over seven collections:

| | Searches | Median | Longest |
|---|---|---|---|
| no indexing | 13 | 1.0 s | 1.3 s |
| 60 made-up documents being indexed, a search every 4 s | 20 | 0.5 to 0.7 s | 1.1 s |
| the same, a search every 1.5 s | 22 | 0.6 s | 1.3 s |

No search failed or fell back to keywords only. Repeated the same day with the default 4
queue workers: medians 0.5 to 0.7 s, longest 1.5 s in 42 searches, against 0.6 and 1.4 s in
16 without indexing.

The price is indexing speed. After about 100 s with these searches running, of the 60
documents (57 of one chunk, 3 of 20) were finished:

| Version and settings | Finished | Longest search during the load |
|---|---|---|
| 0.6.0, one queue worker | 60 | 1.4 s |
| 0.7.0, four workers, `background.quiet_ms` 1000 (default) | 39 | 1.5 s |
| 0.7.0, four workers, `background.quiet_ms` 200 | 59 | 1.5 s |

One run each, and chunks of unfinished documents are not counted. At this small load one
worker alone was enough too; the case 0.7.0 is for, a large load with several workers, has
not been measured.

**The gateway refuses calls at times (seen 2026-12-31).** On another service, with 0.5.1,
43 embedding calls got HTTP 429 within 3 s; later ones were answered. Which limit was
reached (calls or tokens per time, per key or per model) is not known, nor whether the
answer had a `Retry-After`. Since then indexing pauses after a 429 (spec 14.3).

**Batch API (planned, reported 2026-11-30, not verified).** CERN intends to enable the
gateway's batch interface, the LiteLLM proxy's OpenAI-compatible
[batches](https://docs.litellm.ai/docs/batches) (`/v1/files`, `/v1/batches`,
`/v1/batches/{id}`, `/v1/files/{id}/content`; JSONL with `custom_id`, `method`, `url`,
`body`; completion window `24h`). The LiteLLM page shows only `/v1/chat/completions` as
a batch target and lists OpenAI, Azure, Vertex, Bedrock, Mistral, vLLM and xAI as
providers, vLLM being run by LiteLLM itself when the server has no Files API. Whether
the gateway will accept `/v1/embeddings` lines for its on-premises embedding models is
the open question. Use for pg-retrieve: spec 1.6, "Through a batch API".

Checked 2026-11-30 without a key: `/v1/batches` and `/v1/files` answer 401
("No api key passed in"), as `/v1/models` does, while an unknown path answers 404. The
routes are therefore mounted, which LiteLLM does by default; this says nothing about
whether batches are configured for any model.

Checked 2026-11-30 with a key: **not usable yet.**

- `GET /v1/batches` and `GET /v1/files` answer 200 with empty lists.
- `POST /v1/files` (`purpose=batch`, a one-line JSONL with a `/v1/embeddings` request for
  `embeddinggemma-300m`, fixed test sentence) fails with 500 "files_settings is not set,
  set it on your config.yaml file": the proxy has no file storage configured.
- The same upload as a LiteLLM managed file (`target_model_names=embeddinggemma-300m`)
  fails with 404 from the model's backend, and with the `x-litellm-model` header the
  backend answers "Cannot POST /openai/v1/files". The serving backend of the embedding
  model has no Files API, so batches would have to be run by LiteLLM itself.
- Nothing was stored; the file list stays empty.

To re-check when CERN announces it: the same upload, then `POST /v1/batches` with
`endpoint: /v1/embeddings`, turnaround, and a comparison of the vector with the online
route.

## ml.cern.ch: Kubernetes with GPUs (checked 2026-11-16)

Source: [getting started](https://ml.docs.cern.ch/getting-started/),
[serving](https://ml.docs.cern.ch/ml/serving/),
[custom runtimes](https://ml.docs.cern.ch/ml/serving/custom-runtime/).

This is a Kubeflow platform, separate from OpenShift PaaS. It is where bulk embedding
runs (a T4 16 GB in the personal namespace), where Qwen3-Embedding and the qmd
query-expansion model can be served for evaluation, and the fallback for hosting a
cross-encoder reranker if LLM reranking proves too slow.

- Personal namespace equals the CERN username. kubectl with the OIDC plugin, kubeconfig
  from `https://ml-public.web.cern.ch/config`, context `ml-prod`. CERN SSO tokens last 10 h.
- GPU limits per personal namespace: 1 Nvidia and 2 AMD. Flavors: H100 94 GB and 47 GB
  MIG slices, A100 40 GB, T4 16 GB, V100S 32 GB, RTX6000 96 GB, AMD MI50 and MI100.
  Requested with `nodeSelector: nvidia.com/gpu.product` and `resources.limits`.
- Interactive sessions are Kubeflow notebooks, culled after 8 h idle, not reachable from
  outside CERN.
- Serving is KServe. The HuggingFace runtime has a vLLM backend and exposes an
  OpenAI-compatible `/openai/v1/chat/completions` route under
  `https://ml.cern.ch/serving/<user>/<name>/`. Endpoints need a bearer token created with
  `kubectl create token default-viewer --duration=168h --audience=istio-ingressgateway.istio-system.svc.cluster.local`,
  seven days by default. Embedding or rerank models are not documented as supported;
  a custom runtime from an image in the CERN GitLab registry would be needed.
- Reachability between the two platforms: a pod on ml.cern.ch reaches a PaaS route
  (`*.app.cern.ch`, limited to CERN ranges; seen 2026-12-19, below). The other
  direction, a PaaS pod calling a KServe endpoint on ml.cern.ch, is not documented and
  not tried. Confirm before planning on it.

### vLLM on a T4 (measured 2026-12-15)

One pod with `vllm/vllm-openai:v0.35.0` serving `google/embeddinggemma-300m` at commit
`57c266a740f537b4dc058e1b0cda161fd15afa75`, `--runner=pooling --dtype=float32`, on a
Tesla T4 (driver 590.48.01).

- **Attention backend:** `TRITON_ATTN`, chosen by vLLM; it reports FlashAttention 2 as
  unsupported on this GPU.
- **Throughput:** 6,191 to 6,316 tokens/s in batches (about 7.3 texts of 852 tokens per
  second), 5,928 tokens/s one text at a time; larger batches or more clients do not help.
  Synthetic texts. 150,000 chunks of 900 tokens would take about 6 hours.
- **GPU memory:** 1.7 GB used.
- **Same vectors as the gateway:** cosine 1.000000 and norm 1.0 on 8 generic inputs
  (query and document prefixes, no prefix, German, LaTeX, one long text). This was an
  ad-hoc comparison, not `pg-retrieve embed-check`, which needs a service.
- **Dense layers applied:** vLLM's vectors equal a Transformers reference with mean
  pooling and both dense layers (cosine 1.000000); without them the cosine is about 0.
- **Start:** the image (10 GB) took 4 minutes to pull from Docker Hub; with it on the node,
  the pod was ready in under 2 minutes.
- **Platform rules:** pods that set CPU or memory are rejected; the cluster assigned 24
  CPUs and 140 GB to the GPU container. Containers do not run with a writable home, and
  vLLM fails without one, so `HOME` points to a volume.
- Users cannot list nodes. The T4 label is `nvidia.com/gpu.product: Tesla-T4`.

### Compatibility check and fill (2026-12-19)

The pod of `deploy/gpu-worker/pod.yaml` (vLLM v0.35.0, the same model commit, worker
image `pg-retrieve:0.2.1`) on node `ml-004-t4-01`, against pg-retrieve 0.2.1 on OpenShift
PaaS with the gateway's `embeddinggemma-300m` as the index's model. Collection
`test/gpu-trial`, three synthetic documents.

- **`pg-retrieve embed-check test/gpu-trial default --json`:** passed. Lowest cosine
  0.9999999999992 for documents and 0.9999999999989 for queries (threshold 0.99),
  `nearest_agree` 1.0, fingerprint `c9e05b935da6ce14`. Three samples, as many as the
  index had documents.
- **`pg-retrieve fill test/gpu-trial gemma-t4 --limit 20`** into an index created with
  `fill: "none"`: the check again (cosine 1.000000), then 3 documents filled, 0 failed,
  in 1.9 s. Too little text for a throughput figure; the 2026-12-15 figure above stands.
  The index then stayed `building` until an admin marked it ready with
  `PUT /collections/test/gpu-trial/indexes/gemma-t4/status`, as `docs/spec.md` 3.5 intends:
  the server does not decide when a worker's index is complete.
- **Same search results:** a query on `default` (gateway vectors) and on `gemma-t4`
  (vLLM vectors) returns the same chunks in the same order, vector scores equal to
  about 1e-6.
- **Network:** the worker pod on ml.cern.ch reached the PaaS route
  (`*.app.cern.ch`, limited to CERN ranges); the PaaS pod reached DBOD and
  `aigw.cern.ch`.
- **Token:** a token with a role ceiling and collection pattern has no
  service-administrator powers (`docs/spec.md` 1.3), so its principal needs a grant on
  the collection, here `write` on `test/*`.

### Rebuild from a SLURM cluster outside CERN (2026-12-31)

`deploy/slurm-worker` on the CLIP cluster in Vienna, one GPU, vLLM v0.35.0 and
pg-retrieve 0.5.1, against the AMALDI trial (0.5.1, database on DBOD with 1 GB of
`shared_buffers`): the DELPHI collections still on chunker version 2, rebuilt with
version 3.

- **Vectors:** `embed-check` against the gateway passed with cosine 1.000000 for documents
  and queries.
- **Result:** 3,271 documents in five collections, 82,746 chunks, none failed.
- **Time:** the four large collections (3,239 documents) took 47 minutes in one job,
  about 29 chunks per second; the T4 worker needed about 3 hours for the first load.
- **Shortened inputs:** 543 of these chunks (0.7%) were over the model's 2,048 tokens and
  were embedded from a shortened text. In a sample they were number-heavy tables of about
  3,000 characters (estimated, not counted with the model's tokenizer).
- **`index:rebuild`** took 15 to 30 s per large collection, well below the route's timeout
  of 120 s.
- **Uploads:** 3,281 requests, median 0.7 s, 99% under 8.5 s. Requests around 10 s came
  with the theses, whose batches are the largest (up to 256 chunks). Two requests took 21
  and 27 s although others passed in 1 to 3 s meanwhile; one of them belonged to a
  collection whose largest document has 43 chunks. The likely cause is PostgreSQL merging
  the pending list of the GIN index on `chunks` (`fastupdate`, 4 MB) into the index; this is
  not confirmed, since the instance logs no slow statements. No request failed. Before the
  next large load, `log_min_duration_statement` on the instance would show it.
- **Network:** a job outside CERN reaches the route only after its cluster's outgoing
  address is added to the route's allowed addresses, next to the CERN ranges. It was added
  to `/api` only, and removed after the run together with the job's token.

## OpenShift PaaS: application URLs (docs read 2026-12-20)

From the PaaS docs page "Application URLs" on https://paas.docs.cern.ch/, which needs a
CERN SSO login.

- **Default:** a project's URL is `<project>.app.cern.ch`; with several services,
  `<service>-<project>.app.cern.ch`.
- **Standard domains:** a route's host may be any name under `app.cern.ch`,
  `web.cern.ch` or `docs.cern.ch` that is not already used or reserved. Saving a route whose
  host is taken fails. The docs do not say how the three domains differ.
- **Certificate:** the default certificate covers `*.app.cern.ch`, `*.web.cern.ch` and
  `*.docs.cern.ch`; nothing to do for those.
- **Other domains:** an existing `*.cern.ch` name (only to keep a name when moving to
  PaaS) or an external domain (`*.cern`, `*.io`, ...) needs a ticket to the PaaS Service
  Element, and then a certificate from Let's Encrypt with the route annotation
  `kubernetes.io/tls-acme: "true"`. That works even for a route that is not visible from
  the Internet; Let's Encrypt's weekly limits for `cern.ch` can delay it.
- **SSO depends on the host:** after a host change, the CERN authentication setup has to be
  redone. Settle the names before registering an application for SSO.
- **Staging cluster** (https://paas-stg.cern.ch): domains `apptest.cern.ch` and
  `webtest.cern.ch`, never visible outside CERN, no Let's Encrypt.

The pg-retrieve deployments first followed `<service>-<project>`. Since 2026-12-26 the
AMALDI trial has one name for all its services, `delphi-amaldi.app.cern.ch`, with a route
per path (`/api`, `/mcp`); its old name `search-delphi-amaldi` was removed on 2026-12-31.
`search-mbi-chat` still follows the convention. A route's DNS entry appeared about a minute after `oc apply`.

### Network visibility (docs read 2026-12-20)

From the PaaS docs page "Network visibility", same site.

- **Default:** a new route is reachable from CERN networks only; connections from outside
  are dropped. The docs give this as time to finish the setup, "such as protecting it with
  login", before going on the Internet.
- **The annotation** `haproxy.router.openshift.io/ip_whitelist` controls it:
  - not set: the platform inserts the CERN ranges (`2001:1458::/32 2001:1459::/32
    FD01:1458::/32 FD01:1459::/32 10.0.0.0/8 100.64.0.0/10 128.141.0.0/16 128.142.0.0/16
    137.138.0.0/16 172.16.0.0/12 188.184.0.0/15 192.16.155.0/24 192.16.165.0/24
    192.91.242.0/24 192.168.0.0/16 194.12.128.0/18`);
  - empty string `""`: no restriction, any client on the Internet;
  - removed: the default comes back, so a route is only open while the annotation is
    present and empty.
- **Commands:** `oc annotate route/<name> haproxy.router.openshift.io/ip_whitelist='' --overwrite`
  opens a route; `oc annotate route/<name> haproxy.router.openshift.io/ip_whitelist-`
  closes it again. The web console does the same under Edit Annotations.
- **No approval** is mentioned for opening a single route. Making Internet the default
  for every new route of a project needs a ticket to the PaaS Service Element.
- **Other router options:** the same annotations configure timeouts and rate limiting
  (OKD documentation), which per-user limits on a public route could use.

The pg-retrieve deployments keep the default. Opening one is a decision recorded in its
deployment package; for AMALDI it waits for sign-in through CERN SSO and the rights rules
of `docs/amaldi-agent-design-notes.md` section 5.

## registry.cern.ch: pull-through image cache (checked 2026-12-15)

Harbor, with public proxy projects for `docker.io`, `ghcr.io`, `quay.io`, `gcr.io`,
`nvcr.io`, `registry.k8s.io` and `k8s.gcr.io`. Put `registry.cern.ch/` in front of the
full upstream name. Anonymous manifest requests from lxplus succeeded for:

- `registry.cern.ch/docker.io/vllm/vllm-openai:v0.35.0`, with the same digest as on
  Docker Hub (`sha256:626d4b15...`).
- `registry.cern.ch/ghcr.io/mbi-ai-dev/pg-retrieve:0.2.0`.

Pulls from nodes work (2026-12-19): `registry.cern.ch/docker.io/vllm/vllm-openai:v0.35.0`
on an ml.cern.ch node, `registry.cern.ch/ghcr.io/mbi-ai-dev/pg-retrieve:0.2.1` on both an
ml.cern.ch and a PaaS node.

## MONIT: telemetry (docs read 2026-11-29)

From https://monit.docs.cern.ch/ (pages dated 2026-07-31 and 2026-11-13). Read, not yet
tested from this service.

- **OTLP for metrics and logs, no traces.** Endpoint `monit-otlp.cern.ch`, port 4319 for
  HTTP and 4316 for gRPC, paths `/v1/metrics` and `/v1/logs`, HTTP Basic auth with the
  tenant name and password. OTLP is "the main integration point going forward"
  (metrics/otlp); the JSON and ActiveMQ inputs are legacy.
- **No tracing backend.** No traces endpoint and no Tempo or Jaeger offering in the docs.
  Traces need another receiver (our own Tempo or Jaeger, or a self-hosted Langfuse), or
  stay off.
- **Where data lands.** Metrics go to Mimir, which Grafana reads as a Prometheus data
  source (`https://monit-prom-lts.cern.ch/prometheus/`). Logs go to the
  `monit-timberprivate` OpenSearch cluster, in indices `monit-logs-ss4o_<tenant>*`,
  which Grafana reads with the `<tenant>_ro` user.
- **Retention.** OTLP logs 30 days. Metrics 40 days, or 5 years on request.
- **Onboarding.** A tenant is the first step: a SNOW ticket at https://cern.ch/monit-support
  with the tenant name, Teigi service name, responsible e-group, expected volume and rate,
  and access method. Credentials come through `tbag`; for Kubernetes or custom
  applications MONIT can create the Teigi service and share them with the e-group.
- **Not answered by the pages read:** quotas or cost, rules on personal data in logs,
  anything specific to OpenShift. The FAQ and the Kubernetes pages were not read yet.
- **Consequence for pg-retrieve** (spec 15.6): metrics and logs to MONIT through the
  per-signal OTLP variables, with Basic auth in `OTEL_EXPORTER_OTLP_HEADERS`; traces to a
  separate receiver or nowhere. Content capture (15.5) stays off towards MONIT: it is a
  shared service whose personal-data rules are not documented.

## xldap: e-groups over LDAP (checked 2026-12-05)

Checked from lxplus with bonsai 1.6.0 (the client of the `ldap` group source, spec
1.12), read-only and anonymous: the root DSE, two base entries, and one group search
for a DN that does not exist. No user was looked up.

- `xldap.cern.ch` answers on LDAPS (636) and on 389 with StartTLS. **Anonymous bind
  works** for both.
- The server certificate verifies against the system CA bundle on lxplus (bonsai's
  bundled libldap uses it when no `ca_file` is set), and the host name check passes
  for the DNS alias. A container image needs the CERN CA in its trust store, or
  `ca_file` pointing at it.
- Checked from inside the pg-retrieve image (python:3.14-slim, Debian's bundle at
  `SSL_CERT_FILE`, 2026-12-05): LDAPS to xldap **fails** certificate verification,
  while `auth.cern.ch` and `aigw.cern.ch` verify (public CAs). A CERN deployment adds
  the CERN root and issuing CAs in an image layer of its own, or mounts them and sets
  `ca_file` (spec 16.4).
- The paged-results control (1.2.840.113556.1.4.319) is supported.
- `OU=Users,OU=Organic Units,DC=cern,DC=ch` and `OU=e-groups,OU=Workgroups,DC=cern,DC=ch`
  exist, so the example of spec 1.10 has the right bases.
- A group search with Active Directory's in-chain rule
  (`member:1.2.840.113556.1.4.1941:=`) is accepted under the e-groups base.
- Still open: that `(cn={username})` finds a user by login name, and the results of a
  real nested lookup; and whether OpenShift PaaS can reach xldap.

## Support

- DBOD: SNOW ticket to the DBOD service.
- ML platform and gateway: Mattermost channel, SNOW, the "LLM Consultancy" SNOW form,
  office hours Wednesdays 15:00 CET.
