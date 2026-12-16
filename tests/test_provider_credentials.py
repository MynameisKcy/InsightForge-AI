import pytest

from model import factory


def test_user_endpoint_requires_its_own_credential(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-key-0001")
    monkeypatch.setenv("INSIGHTFORGE_ALLOWED_MODEL_ENDPOINTS", "https://model.example.invalid/v1")
    monkeypatch.setattr(factory, "_load_user_override", lambda _: {
        "llm_base_url": "https://model.example.invalid/v1",
    })

    with pytest.raises(factory.ModelConfigurationError):
        factory._build_chat_model("sample-user")


def test_operator_gateway_requires_explicit_gateway_key(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-key-0001")
    monkeypatch.setenv("LLM_BASE_URL", "https://gateway.example.invalid/v1")
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    with pytest.raises(factory.ModelConfigurationError):
        factory._build_chat_model()


def test_stored_endpoint_requires_operator_approval(monkeypatch):
    monkeypatch.delenv("INSIGHTFORGE_ALLOWED_MODEL_ENDPOINTS", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setattr(factory, "_load_user_override", lambda _: {
        "llm_base_url": "https://model.example.invalid/v1",
        "llm_api_key": "fixture-key-0002",
    })

    with pytest.raises(factory.ModelConfigurationError):
        factory._build_chat_model("sample-user")


def test_allowed_endpoint_uses_only_the_users_credential(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-key-0001")
    monkeypatch.setenv("INSIGHTFORGE_ALLOWED_MODEL_ENDPOINTS", "https://model.example.invalid/v1")
    monkeypatch.setattr(factory, "_load_user_override", lambda _: {
        "llm_base_url": "https://model.example.invalid/v1",
        "llm_api_key": "fixture-key-0002",
    })

    model = factory._build_chat_model("sample-user")

    assert model.openai_api_key.get_secret_value() == "fixture-key-0002"


def test_builtin_dashscope_endpoint_uses_operator_dashscope_key(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-key-0001")
    monkeypatch.setenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")

    model = factory._build_chat_model()

    assert model.openai_api_key.get_secret_value() == "fixture-key-0001"
