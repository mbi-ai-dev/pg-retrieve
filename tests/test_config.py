from __future__ import annotations

from pathlib import Path

import pytest

from pg_retrieve.config import (
    Config,
    ConfigError,
    LdapGroups,
    StaticGroups,
    load_config,
    missing_secrets,
    read_secret,
)

GEMMA = {
    "backend": "openai",
    "endpoint": "gw",
    "model": "embeddinggemma-300m",
    "repository": "google/embeddinggemma-300m",
    "revision": "r1",
    "dimension": 768,
    "query_prefix": "task: search result | query: ",
    "document_prefix": "title: none | text: ",
    "max_input_tokens": 2048,
}


def write(tmp_path: Path, text: str) -> dict[str, str]:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return {"PG_RETRIEVE_CONFIG": str(path)}


def test_defaults_need_nothing() -> None:
    cfg = load_config({})
    assert cfg.database.schema_ == "retrieve"
    assert cfg.search.rrf.k == 60
    assert cfg.auth.groups == [StaticGroups(source="static")]
    assert not cfg.search.expand.enabled
    assert cfg.models.embedding == {}


def test_libpq_and_unrelated_variables_are_ignored() -> None:
    env = {"PGHOST": "dbod.example", "PGR_MODEL_API_KEY": "k", "PGR_TEST_DSN": "x"}
    assert load_config(env) == load_config({})


def test_file_and_overrides(tmp_path: Path) -> None:
    env = write(tmp_path, "search:\n  rrf: {k: 40}\n  lex_k: 10\n")
    env["PGR_SEARCH__RRF__K"] = "20"
    env["PGR_AUTH__ADMINS"] = "[local:admin, 'egroup:x']"
    cfg = load_config(env)
    assert cfg.search.rrf.k == 20  # the override wins
    assert cfg.search.lex_k == 10  # the file's sibling key is kept
    assert cfg.auth.admins == ["local:admin", "egroup:x"]


def test_unknown_key_in_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"search\.rrf\.kk"):
        load_config(write(tmp_path, "search:\n  rrf: {kk: 40}\n"))


def test_unknown_section_override_is_an_error() -> None:
    with pytest.raises(ConfigError, match="no section 'serach'"):
        load_config({"PGR_SERACH__LEX_K": "3"})


def test_unknown_key_override_is_an_error() -> None:
    with pytest.raises(ConfigError, match=r"search\.lexk"):
        load_config({"PGR_SEARCH__LEXK": "3"})


def test_env_references(tmp_path: Path) -> None:
    text = (
        "models:\n"
        "  endpoints:\n"
        "    gw: {base_url: '${MODEL_BASE_URL}', api_key_secret: PGR_MODEL_API_KEY}\n"
        "server:\n"
        "  public_url: '${PUBLIC_URL:-http://x:1}'\n"
    )
    env = write(tmp_path, text) | {"MODEL_BASE_URL": "https://gw.example/"}
    cfg = load_config(env)
    assert cfg.models.endpoints["gw"].base_url == "https://gw.example/"
    assert cfg.server.public_url == "http://x:1"


def test_unset_reference_without_default_is_an_error(tmp_path: Path) -> None:
    env = write(tmp_path, "server: {public_url: '${NOPE}'}\n")
    with pytest.raises(ConfigError, match=r"server\.public_url: \$\{NOPE\} is not set"):
        load_config(env)


def test_missing_file_is_an_error() -> None:
    with pytest.raises(ConfigError, match="PG_RETRIEVE_CONFIG"):
        load_config({"PG_RETRIEVE_CONFIG": "/nonexistent/config.yaml"})


def test_model_references_are_checked() -> None:
    with pytest.raises(ValueError, match="unknown endpoint 'gw'"):
        Config.model_validate({"models": {"embedding": {"gemma": GEMMA}}})
    with pytest.raises(ValueError, match="unknown model 'nope'"):
        Config.model_validate({"index": {"embedding": "nope"}})


def test_only_endpoint_models() -> None:
    """No in-process backend (14.3); an embedding model without endpoint is worker-only."""
    with pytest.raises(ValueError, match="backend"):
        Config.model_validate({"models": {"embedding": {"g": {**GEMMA, "backend": "local"}}}})
    with pytest.raises(ValueError, match="local"):
        Config.model_validate({"models": {"local": {"model_dir": "/models"}}})
    with pytest.raises(ValueError, match="endpoint"):
        Config.model_validate({"models": {"chat": {"c": {"model": "small"}}}})
    worker = {k: v for k, v in GEMMA.items() if k not in ("backend", "endpoint")}
    c = Config.model_validate({"models": {"embedding": {"g": worker}}})
    assert c.models.embedding["g"].endpoint is None
    assert c.models.embedding["g"].backend == "openai"


def test_enabled_stage_needs_model_and_prompt() -> None:
    chat = {"backend": "openai", "endpoint": "gw", "model": "small"}
    models = {"endpoints": {"gw": {"base_url": "u"}}, "chat": {"small": chat}}
    with pytest.raises(ValueError, match="needs a model"):
        Config.model_validate({"search": {"expand": {"enabled": True}}})
    expand = {"enabled": True, "model": "small", "prompt": "expand_hep"}
    with pytest.raises(ValueError, match="undefined prompt 'expand_hep'"):
        Config.model_validate({"models": models, "search": {"expand": expand}})
    ok = Config.model_validate(
        {
            "models": models,
            "prompts": {"expand_hep": {"version": 1, "text": "..."}},
            "search": {"expand": expand},
        }
    )
    assert ok.search.expand.enabled
    assert {"expand_default", "rerank_default", "expand_hep"} <= set(ok.prompts)


def test_shipped_prompts_can_be_replaced() -> None:
    shipped = Config().prompts
    assert shipped["expand_default"].version == 1
    assert "rerank_default" in shipped
    mine = Config.model_validate({"prompts": {"rerank_default": {"version": 7, "text": "x"}}})
    assert mine.prompts["rerank_default"].version == 7
    assert mine.prompts["expand_default"] == shipped["expand_default"]


def test_fingerprint_ignores_serving_details() -> None:
    a = Config.model_validate(
        {"models": {"endpoints": {"gw": {"base_url": "u"}}, "embedding": {"g": GEMMA}}}
    )
    local = {**GEMMA, "endpoint": None, "model": "gemma-on-a-worker"}
    b = Config.model_validate({"models": {"embedding": {"g": local}}})
    assert a.models.embedding["g"].fingerprint == b.models.embedding["g"].fingerprint
    changed = {**GEMMA, "query_prefix": "query: "}
    c = Config.model_validate(
        {"models": {"endpoints": {"gw": {"base_url": "u"}}, "embedding": {"g": changed}}}
    )
    assert c.models.embedding["g"].fingerprint != a.models.embedding["g"].fingerprint
    assert len(a.models.embedding["g"].fingerprint) == 16


def test_config_hash_follows_results_not_deployment() -> None:
    base = load_config({})
    moved = load_config(
        {"PGR_SERVER__PORT": "9000", "PGR_DATABASE__POOL_MAX": "50", "PGR_AUTH__ADMINS": "[a]"}
    )
    assert moved.config_hash == base.config_hash
    tuned = load_config({"PGR_SEARCH__RRF__K": "40"})
    assert tuned.config_hash != base.config_hash
    timeout = load_config({"PGR_SEARCH__TIMEOUT_MS": "1000"})
    assert timeout.config_hash != base.config_hash
    embed = load_config({"PGR_SEARCH__EMBED__TIMEOUT_MS": "1000"})
    assert embed.config_hash != base.config_hash


def test_hash_and_info_leave_out_urls_and_secrets() -> None:
    gw = {"base_url": "https://secret.example/", "api_key_secret": "PGR_KEY"}
    a = Config.model_validate({"models": {"endpoints": {"gw": gw}}})
    b = Config.model_validate({"models": {"endpoints": {"gw": {"base_url": "https://other/"}}}})
    assert a.config_hash == b.config_hash
    sections = a.results_sections()
    assert "secret.example" not in str(sections)
    assert "PGR_KEY" not in str(sections)
    later = Config.model_validate(
        {"models": {"endpoints": {"gw": {**gw, "background": {"quiet_ms": 5}}}}}
    )
    assert later.config_hash == a.config_hash  # when indexing calls run changes no result


def test_prompt_text_does_not_enter_the_hash() -> None:
    a = Config.model_validate({"prompts": {"p": {"version": 1, "text": "one"}}})
    b = Config.model_validate({"prompts": {"p": {"version": 1, "text": "two"}}})
    c = Config.model_validate({"prompts": {"p": {"version": 2, "text": "two"}}})
    assert a.config_hash == b.config_hash != c.config_hash


def test_group_sources() -> None:
    cfg = Config.model_validate(
        {
            "auth": {
                "groups": [
                    "static",
                    {
                        "source": "ldap",
                        "url": "ldaps://x",
                        "base_dn": "dc=x",
                        "prefix": "egroup:",
                        "bind_password_secret": "PGR_LDAP_PW",
                    },
                    {"source": "mydir", "prefix": "my:", "anything": 1},
                ]
            }
        }
    )
    kinds = [type(g).__name__ for g in cfg.auth.groups]
    assert kinds == ["StaticGroups", "LdapGroups", "PluginGroups"]
    assert isinstance(cfg.auth.groups[1], LdapGroups)
    assert cfg.secret_names() == ["PGR_LDAP_PW"]
    with pytest.raises(ValueError, match="base_dn"):
        Config.model_validate({"auth": {"groups": [{"source": "ldap", "url": "u", "prefix": "p"}]}})


def test_oidc_needs_an_issuer() -> None:
    with pytest.raises(ValueError, match="at least one issuer"):
        Config.model_validate({"auth": {"providers": ["token", "oidc"]}})


def test_secrets(tmp_path: Path) -> None:
    cfg = Config.model_validate(
        {"models": {"endpoints": {"gw": {"base_url": "u", "api_key_secret": "PGR_K"}}}}
    )
    assert missing_secrets(cfg, {}) == ["PGR_K"]
    assert read_secret("PGR_K", {"PGR_K": "v"}) == "v"
    f = tmp_path / "k"
    f.write_text("from-file\n")
    assert read_secret("PGR_K", {"PGR_K_FILE": str(f)}) == "from-file"
    assert missing_secrets(cfg, {"PGR_K_FILE": str(f)}) == []
    with pytest.raises(ConfigError, match="PGR_K is not set"):
        read_secret("PGR_K", {})


def test_position_weights_end_with_the_rest() -> None:
    with pytest.raises(ValueError, match="rank null"):
        Config.model_validate({"search": {"rerank": {"position_weights": [[3, 0.7]]}}})


def test_example_file_is_valid() -> None:
    example = Path(__file__).parent.parent / "config.example.yaml"
    env = {
        "PG_RETRIEVE_CONFIG": str(example),
        "OIDC_DISCOVERY_URL": "https://sso.example/.well-known/openid-configuration",
        "MODEL_BASE_URL": "https://models.example/",
        "CHAT_MODEL": "small-chat",
    }
    cfg = load_config(env)
    assert cfg.index.embedding == "gemma"
    assert cfg.models.chat["small"].model == "small-chat"
    assert cfg.secret_names() == ["PGR_MODEL_API_KEY"]


@pytest.mark.parametrize("name", ["pg_retrieve", "pg_x", "Retrieve", "1abc", "a-b", ""])
def test_schema_names_postgresql_cannot_create_are_refused(name: str) -> None:
    with pytest.raises(ConfigError, match="schema"):
        load_config({"PGR_DATABASE__SCHEMA": name})


@pytest.mark.parametrize("name", ["retrieve", "pgr", "my_pg_retrieve", "_x1"])
def test_valid_schema_names(name: str) -> None:
    assert load_config({"PGR_DATABASE__SCHEMA": name}).database.schema_ == name


@pytest.mark.parametrize("command", [["migrate", "--check"], ["auth", "grants"]])
def test_schema_option_refuses_reserved_names(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from pg_retrieve.cli import main

    with pytest.raises(SystemExit) as exc:
        main([command[0], "--schema", "pg_retrieve", *command[1:]])
    assert exc.value.code == 2
    assert "reserves the prefix pg_" in capsys.readouterr().err


def test_settings_of_the_whole_service() -> None:
    """Index settings that moved out of `index.defaults`, and the exact lexicon (3.1, 2.6)."""
    with pytest.raises(ConfigError, match=r"index\.lexicon instead of index\.defaults\.lexicon"):
        load_config({"PGR_INDEX__DEFAULTS__LEXICON": "physics@1"})
    with pytest.raises(ConfigError, match="exact version"):
        load_config({"PGR_INDEX__LEXICON": "physics@latest"})
    assert load_config({"PGR_INDEX__LEXICON": "physics@12"}).index.lexicon == "physics@12"
