from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "Vesta Smart Assistant"
    API_V1_STR: str = "/api/v1"

    # External APIs - Optional for testing
    OPENAI_API_KEY: str = "test-key"
    HOME_ASSISTANT_URL: str = "http://localhost:8123"
    HOME_ASSISTANT_TOKEN: str = "test-token"
    TELEGRAM_BOT_TOKEN: str = "test-bot-token"
    OPENWEATHER_API_KEY: str = "test-weather-key"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/vesta"

    # General
    DEBUG: bool = True

    # Superuser
    SUPERUSER_EMAIL: str = "admin@admin.com"
    SUPERUSER_PASSWORD: str = "admin"

    # Security - JWT Authentication
    SECRET_KEY: str = "your-secret-key-here-change-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    # Security - API Key for service-to-service communication
    BACKEND_API_KEY: str = "your-backend-api-key-here"
    CRON_SECRET_KEY: str = "dev-cron-secret-key"

    # GCP
    GCP_LOG_NAME: str = "vesta-backend"
    GOOGLE_APPLICATION_CREDENTIALS: str = ""
    GOOGLE_API_KEY: str = ""
    GOOGLE_MODEL_NAME: str = ""
    GEMINI_THINKING_BUDGET: int = 0
    # LLM / Multi-Provider (ADK + LiteLLM)
    CEREBRAS_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""
    LLM_PRIMARY_MODEL: str = ""
    LLM_FALLBACK_MODELS: str = ""
    LLM_SUMMARY_MODEL: str = ""
    LLM_REQUEST_TIMEOUT_SECONDS: float = 25.0
    SYSTEM_INSTRUCTION: str = "You are Vesta, a helpful smart home assistant."
    TELEGRAM_HTML_GUIDELINES: str = (
        "--- TELEGRAM HTML FORMATTING RULES ---\n"
        "You must format all your final user-facing text using HTML tags compatible with Telegram parse mode.\n"
        "Allowed HTML tags:\n"
        "- <b>bold</b> (use <b> instead of Markdown **)\n"
        "- <i>italic</i> (use <i> instead of Markdown *)\n"
        "- <code>code</code> (use <code> instead of backticks `)\n"
        '- <a href="URL">link text</a> (use <a> instead of [text](url))\n'
        "CRITICAL: Never output Markdown formatting (such as **, *, `). Always translate them to equivalent HTML tags. "
        "Malformed or unclosed tags will break the message delivery, so ensure all HTML tags are closed correctly."
    )
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: SecretStr = SecretStr("")
    GOOGLE_REDIRECT_URI: str = ""
    GMAIL_BODY_TRUNCATE_LEN: int = 1500

    # RAG / Knowledge Base
    GOOGLE_DRIVE_FOLDER_ID: str = ""
    FILE_SEARCH_STORE_DISPLAY_NAME: str = "vesta-knowledge-base"
    SESSION_ARCHIVE_ENABLED: bool = True


    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="allow",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
