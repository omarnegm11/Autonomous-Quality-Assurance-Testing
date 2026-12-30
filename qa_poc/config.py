from pathlib import Path
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class BrowserSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    runs_dir: Path = Path("runs")
    browsers_path: Path = Path(".local/browsers")
    browser_headless: bool = True
    browser_locale: str = "en-US"
    expected_chromium: str = ""
    max_seconds: int = Field(default=300, ge=1)


class ModelBrowserSettings(BrowserSettings):
    llm_provider: str = "groq"
    llm_model: str = "qwen/qwen3.8-27b"
    llm_api_key: SecretStr = SecretStr("")
    groq_api_key: SecretStr = Field(default=SecretStr(""), exclude=True)
    llm_base_url: str = ""
    llm_reasoning_effort: str = ""
    llm_rate_limit_retries: int = Field(default=3, ge=0, le=10)
    llm_max_retry_wait_seconds: int = Field(default=60, ge=1, le=600)
    llm_history_enabled: bool = True
    max_actions: int = Field(default=60, ge=1)
    max_model_tokens: int = Field(default=30000, ge=1)
    stop_file: Path | None = None


class FixtureSettings(ModelBrowserSettings):
    test_database_url: SecretStr
    verifier_database_url: SecretStr


def model_api_key(cfg):
    explicit = cfg.llm_api_key.get_secret_value()
    groq_key = getattr(cfg, "groq_api_key", None)
    if not explicit and groq_key is not None and cfg.llm_provider == "groq":
        return groq_key.get_secret_value()
    return explicit
