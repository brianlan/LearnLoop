from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.infrastructure.config.settings import Settings


def test_settings_defaults_to_chat_mode(monkeypatch) -> None:
    """All VLM API mode settings should default to 'chat' for backwards compatibility."""
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")
    
    settings = Settings()
    
    assert settings.helper_vlm_api_mode == "chat"
    assert settings.math_ingestion_vlm_api_mode == "chat"
    assert settings.english_ingestion_vlm_api_mode == "chat"
    assert settings.grading_vlm_api_mode == "chat"
    assert settings.math_solution_vlm_api_mode == "chat"
    assert settings.english_solution_vlm_api_mode == "chat"
    assert settings.math_coaching_vlm_api_mode == "chat"
    assert settings.english_coaching_vlm_api_mode == "chat"


def test_settings_accepts_valid_api_modes(monkeypatch) -> None:
    """Settings should accept both 'chat' and 'responses' as valid API modes."""
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")
    monkeypatch.setenv("HELPER_VLM_API_MODE", "responses")
    monkeypatch.setenv("MATH_INGESTION_VLM_API_MODE", "chat")
    
    settings = Settings()
    
    assert settings.helper_vlm_api_mode == "responses"
    assert settings.math_ingestion_vlm_api_mode == "chat"


def test_settings_rejects_invalid_api_mode(monkeypatch) -> None:
    """Settings should reject invalid API mode values."""
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")
    monkeypatch.setenv("HELPER_VLM_API_MODE", "invalid-mode")

    with pytest.raises(ValidationError) as exc_info:
        Settings()

    # Check that the error mentions the field name
    error_str = str(exc_info.value)
    assert "helper_vlm_api_mode" in error_str.lower()


REASONING_EFFORT_PROFILES = (
    "helper_vlm",
    "variant_generator_vlm",
    "variant_validator_vlm",
    "variant_validator2_vlm",
    "math_ingestion_vlm",
    "english_ingestion_vlm",
    "grading_vlm",
    "math_solution_vlm",
    "english_solution_vlm",
    "math_coaching_vlm",
    "english_coaching_vlm",
)


def test_settings_reasoning_effort_defaults_to_high(monkeypatch) -> None:
    """Every VLM profile should default its reasoning effort to 'high' (#677)."""
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")

    settings = Settings()

    for prefix in REASONING_EFFORT_PROFILES:
        assert getattr(settings, f"{prefix}_reasoning_effort") == "high", prefix


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("helper_vlm_reasoning_effort", "ultra"),
        ("helper_vlm_reasoning_effort", "max"),
        ("math_solution_vlm_reasoning_effort", "ultra"),
    ],
)
def test_settings_rejects_invalid_reasoning_effort(monkeypatch, field, value) -> None:
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")
    monkeypatch.setenv(field.upper(), value)

    with pytest.raises(ValidationError) as exc_info:
        Settings()

    error = exc_info.value.errors()[0]
    assert error["loc"] == (field,)
    assert error["type"] == "literal_error"


def test_math_solution_settings_accepts_max_reasoning_effort(monkeypatch) -> None:
    monkeypatch.setenv("MATH_SOLUTION_VLM_REASONING_EFFORT", "max")

    assert Settings().math_solution_vlm_reasoning_effort == "max"


def test_settings_accepts_valid_reasoning_effort(monkeypatch) -> None:
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")
    monkeypatch.setenv("HELPER_VLM_REASONING_EFFORT", "none")

    settings = Settings()

    assert settings.helper_vlm_reasoning_effort == "none"


def test_all_vlm_roles_have_api_mode_settings(monkeypatch) -> None:
    """Every VLM role should have an api_mode setting."""
    monkeypatch.setenv("HELPER_VLM_ENDPOINT", "https://example.com")
    monkeypatch.setenv("HELPER_VLM_MODEL", "test-model")
    monkeypatch.setenv("HELPER_VLM_API_KEY", "test-key")
    
    settings = Settings()
    
    # All VLM roles should have api_mode settings
    assert hasattr(settings, "helper_vlm_api_mode")
    assert hasattr(settings, "math_ingestion_vlm_api_mode")
    assert hasattr(settings, "english_ingestion_vlm_api_mode")
    assert hasattr(settings, "grading_vlm_api_mode")
    assert hasattr(settings, "math_solution_vlm_api_mode")
    assert hasattr(settings, "english_solution_vlm_api_mode")
    assert hasattr(settings, "math_coaching_vlm_api_mode")
    assert hasattr(settings, "english_coaching_vlm_api_mode")
