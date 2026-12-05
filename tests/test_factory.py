from typing import Any, get_args

import anthropic
import openai
import pytest
from azure import identity
from google import genai

from specster.config import ModelConfig, Provider
from specster.llm.anthropic_chat import AnthropicChat
from specster.llm.factory import (
    _ADAPTERS,
    REPLAY_KEY,
    ProviderConfigError,
    build_chat_model,
)
from specster.llm.gemini_chat import GeminiChat
from specster.llm.openai_chat import OpenAIChat
from specster.llm.traced import TracedModel


def _env_var(name: str, provider: str) -> str:
    return f"environment variable {name} is required for {provider}"


def _setting(what: str, provider: str) -> str:
    return f"models.*.{what} is required for provider {provider}"


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        (ModelConfig(provider="anthropic"), _env_var("ANTHROPIC_API_KEY", "anthropic")),
        (
            ModelConfig(provider="anthropic", api_key_env="MY_KEY"),
            _env_var("MY_KEY", "anthropic"),
        ),
        (
            ModelConfig(provider="bedrock", model="anthropic.claude-haiku-4-5"),
            _setting("region", "bedrock"),
        ),
        (
            ModelConfig(provider="vertex-anthropic", project="p"),
            _setting("region", "vertex-anthropic"),
        ),
        (
            ModelConfig(provider="vertex-anthropic", region="global"),
            _setting("project", "vertex-anthropic"),
        ),
        (
            ModelConfig(provider="openai", model="gpt-5.6-terra"),
            _env_var("OPENAI_API_KEY", "openai"),
        ),
        (
            ModelConfig(provider="openai-compatible", model="m"),
            _setting("base_url", "openai-compatible"),
        ),
        (
            ModelConfig(
                provider="openai-compatible", base_url="http://h/v1", api_key_env="COMPAT_KEY"
            ),
            _env_var("COMPAT_KEY", "openai-compatible"),
        ),
        (
            ModelConfig(provider="azure-openai", api_version="2024-10-21"),
            _setting("base_url", "azure-openai"),
        ),
        (
            ModelConfig(provider="azure-openai", base_url="https://a.openai.azure.com"),
            _setting("api_version", "azure-openai"),
        ),
        (
            ModelConfig(
                provider="azure-openai",
                base_url="https://a.openai.azure.com",
                api_version="2024-10-21",
                api_key_env="AZ_KEY",
            ),
            _env_var("AZ_KEY", "azure-openai"),
        ),
        (
            ModelConfig(provider="gemini", model="gemini-flash-latest"),
            _env_var("GEMINI_API_KEY", "gemini"),
        ),
        (
            ModelConfig(provider="vertex-gemini", region="global"),
            _setting("project", "vertex-gemini"),
        ),
        (
            ModelConfig(provider="vertex-gemini", project="p"),
            _setting("region", "vertex-gemini"),
        ),
    ],
)
def test_missing_required_settings_name_the_key(cfg: ModelConfig, message: str) -> None:
    with pytest.raises(ProviderConfigError) as raised:
        build_chat_model(cfg, {})
    assert str(raised.value) == message


def test_a_provider_without_an_adapter_is_reported() -> None:
    cfg = ModelConfig().model_copy(update={"provider": "mystery"})
    with pytest.raises(ProviderConfigError) as raised:
        build_chat_model(cfg, {})
    assert str(raised.value) == "provider mystery is not wired yet"


def test_replay_needs_no_credentials() -> None:
    for cfg in (
        ModelConfig(provider="anthropic"),
        ModelConfig(provider="bedrock", model="anthropic.claude-haiku-4-5", region="eu-west-1"),
        ModelConfig(provider="vertex-anthropic", region="global", project="p"),
        ModelConfig(provider="openai", model="gpt-5.6-terra"),
        ModelConfig(provider="openai-compatible", model="m", base_url="http://h/v1"),
        ModelConfig(
            provider="azure-openai",
            model="d",
            base_url="https://a.openai.azure.com",
            api_version="2024-10-21",
        ),
        ModelConfig(provider="gemini", model="gemini-flash-latest"),
        ModelConfig(provider="vertex-gemini", model="g", region="global", project="p"),
    ):
        model = build_chat_model(cfg, {}, replay=True)
        assert (model.provider, model.model) == (cfg.provider, cfg.model)


def test_openai_compatible_needs_no_key() -> None:
    cfg = ModelConfig(provider="openai-compatible", model="m", base_url="http://h/v1")
    assert build_chat_model(cfg, {}).provider == "openai-compatible"


@pytest.mark.parametrize(
    ("cfg", "param"),
    [
        (ModelConfig(provider="openai", model="m"), "max_completion_tokens"),
        (ModelConfig(provider="openai-compatible", base_url="http://h/v1"), "max_tokens"),
        (
            ModelConfig(provider="openai", model="m", token_param="max_tokens"),
            "max_tokens",
        ),
    ],
)
def test_openai_token_parameter_defaults_per_provider(cfg: ModelConfig, param: str) -> None:
    model = build_chat_model(cfg, {}, replay=True)
    assert isinstance(model, TracedModel) and isinstance(model.inner, OpenAIChat)
    assert model.inner.token_param == param


@pytest.mark.parametrize(
    "cfg",
    [
        ModelConfig(provider="bedrock", region="eu-west-1"),
        ModelConfig(provider="vertex-anthropic", region="global", project="p"),
        ModelConfig(provider="gemini"),
        ModelConfig(provider="vertex-gemini", region="global", project="p"),
    ],
)
def test_base_url_is_rejected_where_the_provider_cannot_use_it(cfg: ModelConfig) -> None:
    cfg = cfg.model_copy(update={"base_url": "https://proxy.example/v1"})
    with pytest.raises(
        ProviderConfigError, match=f"base_url is not supported for provider {cfg.provider}"
    ):
        build_chat_model(cfg, {}, replay=True)


def test_every_configurable_provider_has_an_adapter() -> None:
    assert set(_ADAPTERS) == set(get_args(Provider))


class Client:
    """Stands in for an SDK client class and keeps the arguments the factory built it with."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        assert not args
        self.kwargs = kwargs


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    for owner, name in (
        (anthropic, "Anthropic"),
        (anthropic, "AnthropicBedrockMantle"),
        (anthropic, "AnthropicVertex"),
        (openai, "OpenAI"),
        (openai, "AzureOpenAI"),
        (genai, "Client"),
    ):
        monkeypatch.setattr(owner, name, Client)
    monkeypatch.setattr(identity, "DefaultAzureCredential", lambda: "credential")
    monkeypatch.setattr(
        identity, "get_bearer_token_provider", lambda *args: ("token provider", *args)
    )


def _client(cfg: ModelConfig, env: dict[str, str], replay: bool = False) -> Client:
    model = build_chat_model(cfg, env, replay)
    assert isinstance(model, TracedModel)
    client = model.inner.client  # type: ignore[attr-defined]
    assert isinstance(client, Client)
    return client


@pytest.mark.usefixtures("sdk")
def test_anthropic_client_gets_the_key_the_proxy_and_the_retries() -> None:
    cfg = ModelConfig(provider="anthropic", base_url="https://proxy.example", max_retries=7)
    assert _client(cfg, {"ANTHROPIC_API_KEY": "sk-a"}).kwargs == {
        "api_key": "sk-a",
        "base_url": "https://proxy.example",
        "max_retries": 7,
    }


@pytest.mark.usefixtures("sdk")
def test_anthropic_key_comes_from_the_configured_variable() -> None:
    cfg = ModelConfig(provider="anthropic", api_key_env="MY_KEY")
    assert _client(cfg, {"MY_KEY": "sk-mine", "ANTHROPIC_API_KEY": "sk-a"}).kwargs["api_key"] == (
        "sk-mine"
    )


@pytest.mark.usefixtures("sdk")
@pytest.mark.parametrize("replay", [False, True])
def test_bedrock_client_skips_auth_only_in_replay(replay: bool) -> None:
    cfg = ModelConfig(provider="bedrock", region="eu-west-1", max_retries=3)
    assert _client(cfg, {}, replay).kwargs == {
        "aws_region": "eu-west-1",
        "max_retries": 3,
        "skip_auth": replay,
    }


@pytest.mark.usefixtures("sdk")
@pytest.mark.parametrize(("replay", "token"), [(False, None), (True, "replay")])
def test_vertex_anthropic_client_takes_a_token_only_in_replay(
    replay: bool, token: str | None
) -> None:
    cfg = ModelConfig(provider="vertex-anthropic", region="global", project="p", max_retries=2)
    assert _client(cfg, {}, replay).kwargs == {
        "project_id": "p",
        "region": "global",
        "max_retries": 2,
        "access_token": token,
    }


@pytest.mark.usefixtures("sdk")
def test_anthropic_chat_carries_the_configured_model_settings() -> None:
    cfg = ModelConfig(provider="bedrock", region="r", model="m-1", max_tokens=321, effort="high")
    model = build_chat_model(cfg, {})
    assert isinstance(model, TracedModel) and isinstance(model.inner, AnthropicChat)
    chat = model.inner
    assert (chat.provider, chat.model, chat.max_tokens, chat.effort) == (
        "bedrock",
        "m-1",
        321,
        "high",
    )


@pytest.mark.usefixtures("sdk")
def test_openai_client_gets_the_key_the_proxy_and_the_retries() -> None:
    cfg = ModelConfig(provider="openai", base_url="https://proxy.example/v1", max_retries=6)
    assert _client(cfg, {"OPENAI_API_KEY": "sk-o"}).kwargs == {
        "api_key": "sk-o",
        "base_url": "https://proxy.example/v1",
        "max_retries": 6,
    }


@pytest.mark.usefixtures("sdk")
def test_openai_key_comes_from_the_configured_variable() -> None:
    cfg = ModelConfig(provider="openai", api_key_env="MY_KEY")
    env = {"MY_KEY": "sk-mine", "OPENAI_API_KEY": "sk-o"}
    assert _client(cfg, env).kwargs["api_key"] == "sk-mine"


@pytest.mark.usefixtures("sdk")
@pytest.mark.parametrize(
    ("api_key_env", "env", "replay", "key"),
    [
        (None, {}, False, "not-needed"),
        ("LOCAL_KEY", {"LOCAL_KEY": "sk-local"}, False, "sk-local"),
        ("LOCAL_KEY", {}, True, REPLAY_KEY),
    ],
)
def test_openai_compatible_client_takes_the_key_only_when_configured(
    api_key_env: str | None, env: dict[str, str], replay: bool, key: str
) -> None:
    cfg = ModelConfig(
        provider="openai-compatible", base_url="http://h/v1", api_key_env=api_key_env, max_retries=5
    )
    assert _client(cfg, env, replay).kwargs == {
        "api_key": key,
        "base_url": "http://h/v1",
        "max_retries": 5,
    }


AZURE = ModelConfig(
    provider="azure-openai",
    base_url="https://a.openai.azure.com",
    api_version="2024-10-21",
    max_retries=2,
)


@pytest.mark.usefixtures("sdk")
@pytest.mark.parametrize(
    ("cfg", "env", "replay", "key"),
    [
        (AZURE, {"AZURE_OPENAI_API_KEY": "az-env"}, False, "az-env"),
        (AZURE, {}, True, REPLAY_KEY),
        (AZURE.model_copy(update={"api_key_env": "AZ_KEY"}), {"AZ_KEY": "az-cfg"}, False, "az-cfg"),
        (AZURE.model_copy(update={"api_key_env": "AZ_KEY"}), {}, True, REPLAY_KEY),
    ],
)
def test_azure_client_with_a_key(
    cfg: ModelConfig, env: dict[str, str], replay: bool, key: str
) -> None:
    assert _client(cfg, env, replay).kwargs == {
        "azure_endpoint": "https://a.openai.azure.com",
        "api_version": "2024-10-21",
        "api_key": key,
        "max_retries": 2,
    }


@pytest.mark.usefixtures("sdk")
def test_azure_client_without_a_key_uses_the_cognitive_services_token() -> None:
    assert _client(AZURE, {}).kwargs == {
        "azure_endpoint": "https://a.openai.azure.com",
        "api_version": "2024-10-21",
        "azure_ad_token_provider": (
            "token provider",
            "credential",
            "https://cognitiveservices.azure.com/.default",
        ),
        "max_retries": 2,
    }


@pytest.mark.usefixtures("sdk")
def test_openai_chat_carries_the_configured_model_settings() -> None:
    cfg = ModelConfig(provider="openai", model="m-2", max_tokens=123)
    model = build_chat_model(cfg, {"OPENAI_API_KEY": "k"})
    assert isinstance(model, TracedModel) and isinstance(model.inner, OpenAIChat)
    chat = model.inner
    assert isinstance(chat.client, Client)
    assert (chat.provider, chat.model, chat.max_tokens) == ("openai", "m-2", 123)


@pytest.mark.usefixtures("sdk")
def test_gemini_client_gets_the_key() -> None:
    cfg = ModelConfig(provider="gemini")
    assert _client(cfg, {"GEMINI_API_KEY": "g-env"}).kwargs == {"api_key": "g-env"}
    cfg = ModelConfig(provider="gemini", api_key_env="MY_KEY")
    assert _client(cfg, {"MY_KEY": "g-mine", "GEMINI_API_KEY": "g-env"}).kwargs == {
        "api_key": "g-mine"
    }


@pytest.mark.usefixtures("sdk")
def test_vertex_gemini_client_uses_application_default_credentials() -> None:
    cfg = ModelConfig(provider="vertex-gemini", region="eu", project="p")
    assert _client(cfg, {}).kwargs == {"vertexai": True, "project": "p", "location": "eu"}


@pytest.mark.usefixtures("sdk")
def test_vertex_gemini_replay_client_carries_a_placeholder_token() -> None:
    cfg = ModelConfig(provider="vertex-gemini", region="eu", project="p")
    kwargs = _client(cfg, {}, replay=True).kwargs
    credentials = kwargs.pop("credentials")
    assert kwargs == {"vertexai": True, "project": "p", "location": "eu"}
    assert credentials.token == "replay"


@pytest.mark.usefixtures("sdk")
def test_gemini_chat_carries_the_configured_model_settings() -> None:
    cfg = ModelConfig(provider="gemini", model="g-1", max_tokens=99, max_retries=3)
    model = build_chat_model(cfg, {"GEMINI_API_KEY": "k"})
    assert isinstance(model, TracedModel) and isinstance(model.inner, GeminiChat)
    chat = model.inner
    assert isinstance(chat.client, Client)
    assert (chat.provider, chat.model, chat.max_tokens, chat.max_retries) == (
        "gemini",
        "g-1",
        99,
        3,
    )
