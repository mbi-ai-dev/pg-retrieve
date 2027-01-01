"""Service configuration (docs/spec.md section 14).

One typed object, read once at start-up. Sources, in increasing priority: defaults in
this module, the YAML file named by PG_RETRIEVE_CONFIG (with ${NAME} references to the
environment), and PGR_<SECTION>__<KEY> environment overrides. Secrets are referred to by
name and read with `read_secret`; they never enter the configuration object.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

from pg_retrieve.prompts import BUILTIN as BUILTIN_PROMPTS

CONFIG_FILE_VAR = "PG_RETRIEVE_CONFIG"
ENV_PREFIX = "PGR_"
ENV_DELIMITER = "__"


class ConfigError(ValueError):
    """The configuration cannot be loaded or is invalid."""


class Section(BaseModel):
    """Base of every section: unknown keys are errors (14.1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# server, database ------------------------------------------------------------------


class ServerConfig(Section):
    host: str = "0.0.0.0"
    port: int = Field(8080, ge=1, le=65535)
    public_url: str = "http://localhost:8080"
    path_prefix: str = Field("", pattern=r"^(/[A-Za-z0-9_-]+)*$")  # before /v1 (11.1)
    cors_origins: list[str] = []
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    log_format: Literal["json", "text"] = "json"


SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


def check_schema_name(name: str) -> str:
    """A schema name the service can create (9.4), or ValueError."""
    if not SCHEMA_NAME.match(name):
        raise ValueError(f"invalid schema name {name!r}: lower-case letters, digits and _")
    if name.startswith("pg_"):
        raise ValueError(f"invalid schema name {name!r}: PostgreSQL reserves the prefix pg_")
    return name


def schema_argument(name: str) -> str:
    """argparse type for --schema: the same rule as the configuration."""
    import argparse

    try:
        return check_schema_name(name)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


class DatabaseConfig(Section):
    """The connection itself comes from the libpq variables (14.2)."""

    schema_: str = Field("retrieve", alias="schema")
    migrate: Literal["auto", "check"] = "auto"
    pool_min: int = Field(1, ge=0)
    pool_max: int = Field(10, ge=1)
    statement_timeout_ms: int = Field(30000, ge=0)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("schema_")
    @classmethod
    def _schema(cls, v: str) -> str:
        return check_schema_name(v)

    @model_validator(mode="after")
    def _pool(self) -> DatabaseConfig:
        if self.pool_min > self.pool_max:
            raise ValueError("pool_min must not exceed pool_max")
        return self


# auth (1.3, 1.4, 1.10) -------------------------------------------------------------

BUILTIN_GROUP_SOURCES = ("static", "claim", "ldap", "authentik")


class StaticGroups(Section):
    source: Literal["static"]
    prefix: str = "local:"


class ClaimGroups(Section):
    source: Literal["claim"]
    path: str
    prefix: str


class LdapGroups(Section):
    source: Literal["ldap"]
    url: str
    base_dn: str
    prefix: str
    nested: bool = False
    bind_dn: str | None = None
    bind_password_secret: str | None = None
    user_base_dn: str | None = None  # None: base_dn (1.12)
    user_filter: str = "(uid={username})"
    group_filter: str = "(member={user_dn})"
    group_name_attr: str = "cn"
    timeout_ms: int = Field(5000, ge=1)
    ca_file: str | None = None  # CA bundle for the server certificate; None: libldap's default


class AuthentikGroups(Section):
    source: Literal["authentik"]
    url: str
    token_secret: str
    prefix: str


class PluginGroups(BaseModel):
    """A group source registered by a package (1.4); its own keys are its business."""

    model_config = ConfigDict(extra="allow", frozen=True)
    source: str
    prefix: str


def _group_tag(value: Any) -> str:
    source = value.get("source") if isinstance(value, dict) else getattr(value, "source", "")
    return source if source in BUILTIN_GROUP_SOURCES else "plugin"


GroupSource = Annotated[
    Annotated[StaticGroups, Tag("static")]
    | Annotated[ClaimGroups, Tag("claim")]
    | Annotated[LdapGroups, Tag("ldap")]
    | Annotated[AuthentikGroups, Tag("authentik")]
    | Annotated[PluginGroups, Tag("plugin")],
    Discriminator(_group_tag),
]


def _expand_group_shorthand(value: Any) -> Any:
    """`groups: [static]` is short for `groups: [{source: static}]`."""
    if isinstance(value, list):
        return [{"source": v} if isinstance(v, str) else v for v in value]
    return value


REFUSED_ALGORITHMS = ("none", "HS256", "HS384", "HS512")


class IssuerConfig(Section):
    discovery: str
    audiences: list[str] = Field(min_length=1)
    algorithms: list[str] = Field(["RS256", "ES256"], min_length=1)
    leeway: int = Field(60, ge=0)
    timeout_ms: int = Field(5000, ge=1)
    name_claim: str = "name"
    email_claim: str = "email"
    username_claim: str = "preferred_username"
    groups: list[GroupSource] = []

    @field_validator("audiences", mode="before")
    @classmethod
    def _one_audience(cls, v: Any) -> Any:
        return [v] if isinstance(v, str) else v

    @field_validator("algorithms")
    @classmethod
    def _algorithms(cls, v: list[str]) -> list[str]:
        refused = [a for a in v if a in REFUSED_ALGORITHMS or a.lower() == "none"]
        if refused:
            raise ValueError(f"refused algorithms: {', '.join(refused)} (1.12)")
        return v

    @field_validator("groups", mode="before")
    @classmethod
    def _shorthand(cls, v: Any) -> Any:
        return _expand_group_shorthand(v)


class AuthConfig(Section):
    providers: list[Literal["token", "oidc", "header"]] = ["token"]
    issuers: dict[str, IssuerConfig] = {}
    groups: list[GroupSource] = Field(default_factory=lambda: [StaticGroups(source="static")])  # type: ignore[arg-type]
    static_file: str | None = None
    header_name: str = "X-Forwarded-User"
    admins: list[str] = []
    token_default_days: int = Field(90, ge=1)
    token_max_days: int = Field(365, ge=1)
    group_cache_ttl: int = Field(300, ge=0)
    claim_max_age: int = Field(604800, ge=0)
    lookup_stale_max: int = Field(86400, ge=0)
    oidc_cache_size: int = Field(10000, ge=0)

    @field_validator("groups", mode="before")
    @classmethod
    def _shorthand(cls, v: Any) -> Any:
        return _expand_group_shorthand(v)

    @model_validator(mode="after")
    def _providers(self) -> AuthConfig:
        if len(set(self.providers)) != len(self.providers):
            raise ValueError("providers must not repeat")
        if "oidc" in self.providers and not self.issuers:
            raise ValueError("the oidc provider needs at least one issuer")
        if self.token_default_days > self.token_max_days:
            raise ValueError("token_default_days must not exceed token_max_days")
        return self


# models (14.3) ---------------------------------------------------------------------


class BackgroundConfig(Section):
    """How the queue's calls give way to searches (14.3)."""

    max_concurrency: int = Field(1, ge=1)
    quiet_ms: int = Field(1000, ge=0)
    max_wait_ms: int = Field(10000, ge=0)
    target_ms: int = Field(1000, ge=1)
    pause_ms: int = Field(10000, ge=1)  # after a 429, doubled while they go on
    pause_max_ms: int = Field(300000, ge=1)


class EndpointConfig(Section):
    base_url: str
    api_key_secret: str | None = None
    timeout_ms: int = Field(30000, ge=1)
    max_concurrency: int = Field(8, ge=1)
    background: BackgroundConfig = BackgroundConfig()


class EmbeddingModel(Section):
    backend: Literal["openai"] = "openai"
    endpoint: str | None = None  # None: the service never calls it, workers fill (14.3)
    model: str
    repository: str
    revision: str
    dimension: int = Field(ge=1)
    normalise: bool = True
    query_prefix: str = ""
    document_prefix: str = ""
    max_input_tokens: int = Field(ge=1)
    batch_size: int = Field(64, ge=1)

    @field_validator("query_prefix")
    @classmethod
    def _no_title_in_query(cls, v: str) -> str:
        if "{title}" in v:  # queries have no document (14.3)
            raise ValueError("the {title} placeholder belongs in document_prefix only")
        return v

    @property
    def fingerprint(self) -> str:
        """16 hex digits over what makes vectors comparable (14.3)."""
        return _short_hash(
            {
                "repository": self.repository,
                "revision": self.revision,
                "dimension": self.dimension,
                "normalise": self.normalise,
                "query_prefix": self.query_prefix,
                "document_prefix": self.document_prefix,
            }
        )


class ChatModel(Section):
    backend: Literal["openai"] = "openai"
    endpoint: str
    model: str
    max_tokens: int = Field(256, ge=1)
    temperature: float = Field(0.0, ge=0.0)
    extra_body: dict[str, Any] = {}  # merged into every request body (14.3)


class ModelsConfig(Section):
    endpoints: dict[str, EndpointConfig] = {}
    embedding: dict[str, EmbeddingModel] = {}
    chat: dict[str, ChatModel] = {}

    @model_validator(mode="after")
    def _endpoints(self) -> ModelsConfig:
        named: dict[str, EmbeddingModel | ChatModel] = {
            **{f"embedding.{k}": v for k, v in self.embedding.items()},
            **{f"chat.{k}": v for k, v in self.chat.items()},
        }
        for name, model in named.items():
            if model.endpoint is not None and model.endpoint not in self.endpoints:
                raise ValueError(f"models.{name}: unknown endpoint {model.endpoint!r}")
        return self


# index, lexical, ingest and smaller sections ----------------------------------------


SERVICE_SETTINGS = ("embedding", "normaliser", "lexicon", "lexical_backend")
"""Index settings that hold for every collection, as `index.<name>` (docs/spec.md 3.1)."""


class IndexDefaults(Section):
    """What a collection can choose, for the index of a new one (3.3)."""

    chunker: str = "markdown"
    chunker_options: dict[str, Any] = {}

    @model_validator(mode="before")
    @classmethod
    def _moved(cls, v: Any) -> Any:
        moved = [n for n in SERVICE_SETTINGS if isinstance(v, dict) and n in v]
        if moved:
            raise ValueError(
                "set for the whole service since 0.8: "
                + ", ".join(f"index.{n} instead of index.defaults.{n}" for n in moved)
            )
        return v


class IndexConfig(Section):
    embedding: str | None = None
    normaliser: str = "none"
    lexicon: str | None = None
    lexical_backend: Literal["auto", "tsvector", "pg_textsearch"] = "auto"
    defaults: IndexDefaults = IndexDefaults()
    vector_type: Literal["halfvec", "vector"] = "halfvec"
    chars_per_token_min: float = Field(1.8, gt=0)

    @field_validator("lexicon")
    @classmethod
    def _exact_lexicon(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"[^@]+@[1-9][0-9]*", v):
            raise ValueError(
                f"{v!r}: name an exact version, such as physics@1, so that every collection"
                " gets the same"
            )
        return v


class Bm25Config(Section):
    k1: float = Field(1.2, ge=0)
    b: float = Field(0.75, ge=0, le=1)
    max_candidates: int = Field(20000, ge=1)
    refresh_interval_s: int = Field(600, ge=0)
    check_interval_s: int = Field(30, ge=0)  # 0: no statistics task (6.5)
    refresh_timeout_s: int = Field(600, ge=1)


class LexicalConfig(Section):
    ranker: Literal["ts_rank_cd", "bm25"] = "ts_rank_cd"
    bm25: Bm25Config = Bm25Config()


class LexiconConfig(Section):
    max_bytes: int = Field(1048576, ge=1)


class IngestConfig(Section):
    max_chars: int = Field(20_000_000, ge=1)
    prune_max_fraction: float = Field(0.2, ge=0, le=1)
    embed_concurrency: int = Field(4, ge=0)
    lease_s: int = Field(600, ge=1)
    retry_base_s: int = Field(30, ge=1)
    max_attempts: int = Field(5, ge=1)


class EmbedConfig(Section):
    cache: bool = True
    check_max_texts: int = Field(32, ge=1)  # compatibility check (14.3)
    check_max_chars: int = Field(20_000, ge=1)


class ChunksConfig(Section):
    history_days: int = Field(30, ge=0)


class ChangesConfig(Section):
    retention_days: int = Field(30, ge=0)


# search (13, 14.4) -----------------------------------------------------------------


class LegWeights(Section):
    lex: float = Field(1.0, gt=0, le=10)
    vec: float = Field(1.0, gt=0, le=10)


class RrfConfig(Section):
    k: int = Field(60, ge=1)
    top_bonus: float = Field(0.0, ge=0)
    leg_weights: LegWeights = LegWeights()
    protect_k: int = Field(0, ge=0)


class VecConfig(Section):
    ef_search: int = Field(100, ge=1)
    max_scan_tuples: int = Field(20000, ge=1)
    exact_max: int = Field(5000, ge=0)


class QueryEmbedConfig(Section):
    """The embedding of a query (14.3)."""

    timeout_ms: int = Field(5000, ge=1)
    second_try_ms: int | None = Field(1000, ge=1)  # None: no second try


class ExpandConfig(Section):
    enabled: bool = False
    backend: Literal["prompt", "qmd"] = "prompt"
    model: str | None = None
    prompt: str = "expand_default"
    max_lex: int = Field(2, ge=0, le=4)
    max_vec: int = Field(2, ge=0, le=4)
    hyde: bool = False
    timeout_ms: int = Field(3000, ge=1)


class RerankConfig(Section):
    enabled: bool = False
    backend: Literal["llm", "cross-encoder"] = "llm"
    model: str | None = None
    prompt: str = "rerank_default"
    max_chars: int = Field(2000, ge=1)
    concurrency: int = Field(4, ge=1)
    timeout_ms: int = Field(5000, ge=1)
    blend: Literal["position", "replace"] = "position"
    position_weights: list[tuple[int | None, float]] = [(3, 0.75), (10, 0.6), (None, 0.4)]

    @field_validator("position_weights")
    @classmethod
    def _weights(cls, v: list[tuple[int | None, float]]) -> list[tuple[int | None, float]]:
        if not v or v[-1][0] is not None:
            raise ValueError("the last position weight must have rank null (all the rest)")
        ranks = [r for r, _ in v[:-1]]
        if any(r is None for r in ranks):
            raise ValueError("position weights must have rank null only last")
        if ranks != sorted(r for r in ranks if r is not None):
            raise ValueError("position weights must have ascending ranks, null only last")
        return v


class SearchCacheConfig(Section):
    query_embeddings: int = Field(10000, ge=0)
    expansions: int = Field(2000, ge=0)
    rerank_scores: int = Field(50000, ge=0)


class SearchConfig(Section):
    timeout_ms: int = Field(15000, ge=1)
    db_timeout_ms: int = Field(5000, ge=1)
    leg_concurrency: int = Field(4, ge=1)
    original_weight: float = Field(2.0, ge=0)
    lex_k: int = Field(50, ge=1)
    vec_k: int = Field(50, ge=1)
    fuse_k: int = Field(30, ge=1)
    snippet_chars: int = Field(300, ge=1)
    max_per_doc: int = Field(3, ge=1)
    limit_max: int = Field(50, ge=1)
    rrf: RrfConfig = RrfConfig()
    vec: VecConfig = VecConfig()
    embed: QueryEmbedConfig = QueryEmbedConfig()
    expand: ExpandConfig = ExpandConfig()
    rerank: RerankConfig = RerankConfig()
    cache: SearchCacheConfig = SearchCacheConfig()


class McpConfig(Section):
    path: str = Field("/mcp", pattern=r"^/[A-Za-z0-9/_-]*$")
    max_chars: int = Field(12000, ge=1)
    allowed_hosts: list[str] = []
    allowed_origins: list[str] = []
    instructions: str = ""  # for every caller: must not name a collection some cannot read
    collection_instructions: dict[str, str] = {}  # name or prefix/*: text for its readers


class TelemetryConfig(Section):
    """Section 15; the exporters themselves use the OTEL_* variables."""

    capture_content: bool = False
    metrics: bool = True
    logs: bool = False


class RestrictedText(Section):
    """Limits the text of documents whose rights value is not open, by caller (1.13)."""

    enabled: bool = False
    field: str = Field("rights", min_length=1)
    open: list[str] | None = None  # required when enabled; [] restricts every document
    snippet_chars: int = Field(200, ge=1)

    @model_validator(mode="after")
    def _open_is_given(self) -> RestrictedText:
        if self.enabled and self.open is None:
            raise ValueError("enabled needs open, the values that mean open ([] for none)")
        return self


class AccessConfig(Section):
    restricted_text: RestrictedText = RestrictedText()


class ExtensionsConfig(Section):
    enabled: list[str] = []


class Prompt(Section):
    version: int = Field(ge=1)
    text: str


# the whole configuration -------------------------------------------------------------

HASHED_SECTIONS = ("models", "index", "lexical", "search", "prompts", "extensions")
"""The sections that can change results, and so enter the config hash (14.6), with
`access.restricted_text`."""


class Config(Section):
    """The effective configuration. Build it with `load_config`."""

    server: ServerConfig = ServerConfig()
    database: DatabaseConfig = DatabaseConfig()
    auth: AuthConfig = AuthConfig()
    access: AccessConfig = AccessConfig()
    models: ModelsConfig = ModelsConfig()
    index: IndexConfig = IndexConfig()
    lexical: LexicalConfig = LexicalConfig()
    lexicon: LexiconConfig = LexiconConfig()
    ingest: IngestConfig = IngestConfig()
    embed: EmbedConfig = EmbedConfig()
    chunks: ChunksConfig = ChunksConfig()
    changes: ChangesConfig = ChangesConfig()
    search: SearchConfig = SearchConfig()
    mcp: McpConfig = McpConfig()
    telemetry: TelemetryConfig = TelemetryConfig()
    extensions: ExtensionsConfig = ExtensionsConfig()
    prompts: dict[str, Prompt] = Field(
        default_factory=lambda: {n: Prompt.model_validate(p) for n, p in BUILTIN_PROMPTS.items()}
    )

    @field_validator("prompts", mode="before")
    @classmethod
    def _shipped_prompts(cls, v: Any) -> Any:
        """The shipped prompts under the configured ones (14.5)."""
        return {**BUILTIN_PROMPTS, **v} if isinstance(v, dict) else v

    @model_validator(mode="after")
    def _references(self) -> Config:
        api = f"{self.server.path_prefix}/v1"
        if self.mcp.path in ("/", "/health", "/ready", api) or self.mcp.path.startswith(f"{api}/"):
            raise ValueError(f"mcp.path: {self.mcp.path} is taken by the HTTP API or a probe")
        emb = self.index.embedding
        if emb is not None and emb not in self.models.embedding:
            raise ValueError(f"index.embedding: unknown model {emb!r}")
        expand, rerank = self.search.expand, self.search.rerank
        if expand.model is not None and expand.model not in self.models.chat:
            raise ValueError(f"search.expand.model: unknown chat model {expand.model!r}")
        if rerank.backend == "llm" and rerank.model and rerank.model not in self.models.chat:
            raise ValueError(f"search.rerank.model: unknown chat model {rerank.model!r}")
        if expand.enabled:
            if expand.backend == "prompt" and expand.model is None:
                raise ValueError("search.expand: enabled with the prompt backend needs a model")
            if expand.backend == "prompt" and expand.prompt not in self.prompts:
                raise ValueError(f"search.expand.prompt: undefined prompt {expand.prompt!r}")
        if rerank.enabled:
            if rerank.model is None:
                raise ValueError("search.rerank: enabled needs a model")
            if rerank.backend == "llm" and rerank.prompt not in self.prompts:
                raise ValueError(f"search.rerank.prompt: undefined prompt {rerank.prompt!r}")
        return self

    def secret_names(self) -> list[str]:
        """Every secret the configuration refers to."""
        names = [e.api_key_secret for e in self.models.endpoints.values() if e.api_key_secret]
        sources = list(self.auth.groups)
        for issuer in self.auth.issuers.values():
            sources += issuer.groups
        for src in sources:
            if isinstance(src, LdapGroups) and src.bind_password_secret:
                names.append(src.bind_password_secret)
            if isinstance(src, AuthentikGroups):
                names.append(src.token_secret)
        return sorted(set(names))

    def results_sections(self) -> dict[str, Any]:
        """The sections that can change results, without URLs and secrets (14.6)."""
        dumped = self.model_dump(mode="json", by_alias=True)
        out = {name: dumped[name] for name in HASHED_SECTIONS}
        out["access"] = {"restricted_text": dumped["access"]["restricted_text"]}
        for endpoint in out["models"]["endpoints"].values():
            endpoint.pop("base_url", None)
            endpoint.pop("api_key_secret", None)
            endpoint.pop("background", None)  # when a vector is made, not which (14.3)
        out["prompts"] = {name: {"version": p.version} for name, p in self.prompts.items()}
        return out

    @property
    def config_hash(self) -> str:
        return _short_hash(self.results_sections())


def _short_hash(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


# loading -----------------------------------------------------------------------------

_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _interpolate(value: Any, env: Mapping[str, str], where: str = "") -> Any:
    """Replace ${NAME} and ${NAME:-default} in string values of the parsed YAML."""
    if isinstance(value, dict):
        return {
            k: _interpolate(v, env, f"{where}.{k}" if where else str(k)) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_interpolate(v, env, f"{where}[{i}]") for i, v in enumerate(value)]
    if not isinstance(value, str):
        return value

    def sub(m: re.Match[str]) -> str:
        name, default = m.group(1), m.group(2)
        if name in env:
            return env[name]
        if default is not None:
            return default
        raise ConfigError(f"{where}: ${{{name}}} is not set and has no default")

    return _REF.sub(sub, value)


def _read_file(path: str, env: Mapping[str, str]) -> dict[str, Any]:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"{CONFIG_FILE_VAR}={path}: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be a mapping")
    result = _interpolate(data, env)
    assert isinstance(result, dict)
    return result


def _overrides(env: Mapping[str, str]) -> dict[str, Any]:
    """PGR_A__B__C=value becomes {"a": {"b": {"c": value}}}, value read as YAML."""
    known = set(Config.model_fields)
    result: dict[str, Any] = {}
    for var in sorted(env):
        if not var.startswith(ENV_PREFIX) or ENV_DELIMITER not in var:
            continue
        path = var[len(ENV_PREFIX) :].lower().split(ENV_DELIMITER)
        if not all(path):
            raise ConfigError(f"{var}: empty key in the path")
        if path[0] not in known:
            raise ConfigError(f"{var}: there is no section {path[0]!r}")
        try:
            value = yaml.safe_load(env[var])
        except yaml.YAMLError as exc:
            raise ConfigError(f"{var}: not a valid value: {exc}") from exc
        node = result
        for key in path[:-1]:
            node = node.setdefault(key, {})
            if not isinstance(node, dict):
                raise ConfigError(f"{var}: conflicts with another override")
        node[path[-1]] = value
    return result


def _merge(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Read the configuration from the file and the overrides in `env` (default os.environ)."""
    env = os.environ if env is None else env
    data: dict[str, Any] = {}
    if env.get(CONFIG_FILE_VAR):
        data = _read_file(env[CONFIG_FILE_VAR], env)
    data = _merge(data, _overrides(env))
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_describe(exc)) from exc


def _describe(exc: ValidationError) -> str:
    lines = ["invalid configuration:"]
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"] if not str(p).startswith("function-"))
        lines.append(f"  {loc or '(top level)'}: {err['msg']}")
    return "\n".join(lines)


def read_secret(name: str, env: Mapping[str, str] | None = None) -> str:
    """A secret by name: the variable itself, or the file named by <name>_FILE (14.2)."""
    env = os.environ if env is None else env
    if name in env:
        return env[name]
    file_var = f"{name}_FILE"
    if file_var in env:
        try:
            return Path(env[file_var]).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise ConfigError(f"secret {name}: cannot read {env[file_var]}") from exc
    raise ConfigError(f"secret {name} is not set (neither {name} nor {file_var})")


def missing_secrets(config: Config, env: Mapping[str, str] | None = None) -> list[str]:
    """Referenced secrets that are not available; the service refuses to start on any."""
    env = os.environ if env is None else env
    return [n for n in config.secret_names() if n not in env and f"{n}_FILE" not in env]


__all__ = [
    "Config",
    "ConfigError",
    "EmbeddingModel",
    "load_config",
    "missing_secrets",
    "read_secret",
]
